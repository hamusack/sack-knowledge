import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from sack_knowledge import plaud
from sack_knowledge.__main__ import main
from sack_knowledge.calendar import apply_calendar_permissions, sync_calendar
from sack_knowledge.embedding import awaiting_embeddings
from sack_knowledge.errors import LocalCommandError
from sack_knowledge.evaluation import build_word_index
from sack_knowledge.query import Query


RECORDING = "synthetic-recording-a"
OTHER = "synthetic-recording-b"
MISSING = "synthetic-recording-missing"


@pytest.fixture
def config(tmp_path):
    return {
        "plaud": {"recording_ids": [RECORDING]},
        "storage": {"database": tmp_path / "test.sqlite", "query_log": tmp_path / "query.jsonl"},
        "limits": {"search": 2000, "get": 6000, "count": 2000},
    }


@pytest.fixture(autouse=True)
def cli(monkeypatch, tmp_path):
    calls, outputs = [], {}
    monkeypatch.chdir(tmp_path)

    def run(args, *, cwd, env, stdin, stdout, stderr, timeout, check):
        command, subcommand, identifier, flag, filename = args
        assert (command, subcommand, flag) == ("plaud", "transcript", "--output")
        assert env["PLAUD_TELEMETRY_DISABLED"] == env["PLAUD_NO_UPDATE_NOTIFIER"] == "1"
        assert stdin == stdout == stderr == plaud.subprocess.DEVNULL
        assert timeout == 60 and check is True
        path = Path(filename)
        assert path.parent.parent == tmp_path / "local"
        assert path.parent == Path(cwd) and path.parent.stat().st_mode & 0o777 == 0o700
        assert not path.exists() and not list(path.parent.iterdir())
        calls.append((identifier, path))
        output = outputs[identifier]
        if callable(output):
            output = output()
        if isinstance(output, Exception):
            raise output
        if output is not None:
            path.write_bytes(output)
        return plaud.subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(plaud.subprocess, "run", run)
    return calls, outputs


def test_manual_sync_chunks_edit_shrink_and_reimport(config, cli, tmp_path, monkeypatch, capsys):
    calls, outputs = cli
    start = "[00:01 - 00:02] Speaker 1: syntheticlychee\n"
    first = start.ljust(plaud.CHUNK_CHARACTERS, "字")
    outputs[RECORDING] = (first + "[00:02] Speaker 2: syntheticpear").encode()
    config_path = tmp_path / "test.toml"
    config_path.write_text(f"""
        [storage]
        database = {json.dumps(str(config['storage']['database']))}
        [plaud]
        recording_ids = ["{RECORDING}", "{RECORDING}"]
    """)
    monkeypatch.setattr("sys.argv", ["sack_knowledge", "--config", str(config_path), "sync", "plaud"])
    assert main() == 0
    assert json.loads(capsys.readouterr().out) == {"changed": 1, "unchanged": 0, "withdrawn": 0}
    assert [identifier for identifier, _ in calls] == [RECORDING]
    assert all(not path.parent.exists() for _, path in calls)
    query = Query(config)
    early, = query.search("syntheticlychee", target="body", source="plaud")["items"]
    late, = query.search("syntheticpear", target="body")["items"]
    chunks = query.get([early["id"], late["id"]])["items"]
    assert chunks[0]["body"] == first
    assert chunks[1]["body"] == "[00:02] Speaker 2: syntheticpear"
    assert early["original_ref"].endswith("#chars=0-2400")
    assert late["original_ref"].endswith("#chars=2400-2432")
    assert early["datetime"] == "" and RECORDING not in json.dumps(chunks)
    assert query.search("syntheticpear", target="body", end="2026-12-24")["total"] == 0

    assert plaud.sync_plaud(config)["unchanged"] == 1
    outputs[RECORDING] = b"syntheticpeach"
    assert plaud.sync_plaud(config)["changed"] == 1
    assert query.search("syntheticlychee", target="body")["total"] == 0
    assert query.search("syntheticpear", target="body")["total"] == 0
    assert query.get([late["id"]])["items"] == []
    assert query.search("syntheticpeach", target="body")["items"][0]["id"] == early["id"]
    config["plaud"]["recording_ids"] = []
    assert plaud.sync_plaud(config)["withdrawn"] == 1
    assert query.get([early["id"]])["items"] == []
    config["plaud"]["recording_ids"] = [RECORDING]
    assert plaud.sync_plaud(config)["changed"] == 1
    assert query.get([early["id"]])["items"][0]["body"] == "syntheticpeach"


def test_withdrawal_survives_failure_and_partial_refresh_rolls_back(config, cli):
    calls, outputs = cli
    outputs.update({RECORDING: b"keptsynthetic", OTHER: b"withdrawnsynthetic"})
    config["plaud"]["recording_ids"] = [RECORDING, OTHER]
    plaud.sync_plaud(config)
    config["plaud"]["recording_ids"] = [RECORDING, MISSING]
    outputs.update({RECORDING: b"unsavedsynthetic", MISSING: None})
    with pytest.raises(LocalCommandError, match="Could not read a Plaud transcript"):
        plaud.sync_plaud(config)
    query = Query(config)
    assert query.search("keptsynthetic", target="body")["total"] == 1
    for text in ("withdrawnsynthetic", "unsavedsynthetic"):
        assert query.search(text, target="body")["total"] == 0
    del config["plaud"]
    assert plaud.sync_plaud(config)["withdrawn"] == 1
    assert query.count("source")["items"] == []
    assert [identifier for identifier, _ in calls] == [RECORDING, OTHER, RECORDING, MISSING]


@pytest.mark.parametrize("more_to_fetch", [False, True])
def test_fetch_allows_concurrent_writes_and_cannot_restore_withdrawn_records(config, cli, more_to_fetch):
    calls, outputs = cli
    config["plaud"]["recording_ids"] = [RECORDING, OTHER]
    outputs.update({RECORDING: b"keptsynthetic", OTHER: b"withdrawnsynthetic"})
    plaud.sync_plaud(config)
    config["plaud"]["recording_ids"] = [RECORDING, MISSING] if more_to_fetch else [RECORDING]
    query = Query(config)

    def withdraw_during_fetch():
        assert query.search("withdrawnsynthetic", target="body")["total"] == 0
        with closing(sqlite3.connect(config["storage"]["database"], timeout=0)) as writer, writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO projects(name) VALUES ('unrelated fixture')")
        narrowed = config | {"plaud": {"recording_ids": []}}
        assert plaud.sync_plaud(narrowed)["withdrawn"] == 1
        return b"discardedsynthetic"

    outputs[RECORDING] = withdraw_during_fetch
    with pytest.raises(LocalCommandError, match="Plaud sync scope changed"):
        plaud.sync_plaud(config)
    assert [identifier for identifier, _ in calls] == [RECORDING, OTHER, RECORDING]
    assert query.count("source")["items"] == []
    assert query.search("discardedsynthetic", target="body")["total"] == 0
    with closing(sqlite3.connect(config["storage"]["database"])) as db:
        assert db.execute("SELECT name FROM projects").fetchall() == [("unrelated fixture",)]


@pytest.mark.parametrize("restore_permission", [False, True])
def test_calendar_permission_change_during_fetch_blocks_publish(config, cli, restore_permission):
    _, outputs = cli
    config["calendar"] = {"accounts": {"alias-a": ["calendar-a"]}}
    config["plaud"]["calendar_records"] = {RECORDING: ["alias-a", "calendar-a", "fixture"]}
    event = {"id": "fixture", "start": {"date": "2025-01-01"}, "end": {"date": "2025-01-02"}}
    sync_calendar(config, "alias-a", "calendar-a", lambda *args, **kwargs: {
        "items": [event], "nextSyncToken": "fixture",
    })

    def revoke_during_fetch():
        apply_calendar_permissions(config | {"calendar": {"accounts": {}}})
        if restore_permission:
            apply_calendar_permissions(config)
        return b"discardedsynthetic"

    outputs[RECORDING] = revoke_during_fetch
    with pytest.raises(LocalCommandError, match="Calendar record or its permission changed"):
        plaud.sync_plaud(config)
    with closing(sqlite3.connect(config["storage"]["database"])) as db:
        assert db.execute("SELECT source, event_id FROM records").fetchall() == [("calendar", None)]
        assert db.execute("SELECT count(*) FROM events").fetchone() == (0,)


@pytest.mark.parametrize("malformed_accounts", [False, True])
def test_withdrawal_survives_calendar_config_errors(config, cli, malformed_accounts):
    calls, outputs = cli
    outputs.update({RECORDING: b"keptsynthetic", OTHER: b"withdrawnsynthetic"})
    config["plaud"]["recording_ids"] = [RECORDING, OTHER]
    plaud.sync_plaud(config)
    config["plaud"]["recording_ids"] = [RECORDING]
    link = ["alias-a", "calendar-a", "fixture"] if malformed_accounts else "malformed"
    config["plaud"]["calendar_records"] = {RECORDING: link}
    if malformed_accounts:
        config["calendar"] = {"accounts": "malformed"}
    with pytest.raises(LocalCommandError):
        plaud.sync_plaud(config)
    query = Query(config)
    assert query.search("withdrawnsynthetic", target="body")["total"] == 0
    assert query.search("keptsynthetic", target="body")["total"] == 1
    assert [identifier for identifier, _ in calls] == [RECORDING, OTHER]


@pytest.mark.parametrize("output", [None, b"", b" \n", b"\xff", b"null\x00byte", b"oversize",
    plaud.subprocess.TimeoutExpired([RECORDING], 60, output=b"synthetic private stdout"),
    plaud.subprocess.CalledProcessError(1, [RECORDING], stderr=b"synthetic private stderr"),
    FileNotFoundError("synthetic private executable path"),
])
def test_cli_failures_are_redacted_and_preserve_previous_data(output, config, cli, capsys, monkeypatch):
    calls, outputs = cli
    outputs[RECORDING] = b"keptsynthetic"
    plaud.sync_plaud(config)
    monkeypatch.setattr(plaud, "MAX_TRANSCRIPT_BYTES", 7)
    outputs[RECORDING] = output
    monkeypatch.setattr("sack_knowledge.__main__.load_config", lambda _: config)
    monkeypatch.setattr("sys.argv", ["sack_knowledge", "sync", "plaud"])
    assert main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "sync failed: Could not read a Plaud transcript. Check CLI availability and authorization.\n"
    assert len({path for _, path in calls}) == 2
    assert all(not path.parent.exists() for _, path in calls)
    assert Query(config).search("keptsynthetic", target="body")["total"] == 1


def test_no_opt_in_does_not_create_db_or_call_cli(config, cli):
    del config["plaud"]
    assert plaud.sync_plaud(config) == {"changed": 0, "unchanged": 0, "withdrawn": 0}
    assert not config["storage"]["database"].exists()
    assert not cli[0]


@pytest.mark.parametrize("identifier", ["--help", "../fixture", "a\x00b", "a b", 123])
def test_invalid_id_rejected_before_cli(config, cli, identifier):
    config["plaud"]["recording_ids"] = [identifier]
    with pytest.raises(LocalCommandError, match="Invalid Plaud recording ID"):
        plaud.sync_plaud(config)
    assert not cli[0]


def test_mapping_uses_exact_authorized_calendar_record(config, cli):
    calls, outputs = cli
    outputs.update({RECORDING: b"transcriptfixture", OTHER: b"secondfixture"})
    config["calendar"] = {"accounts": {"alias-a": ["calendar-a", "calendar-b"]}}
    event = {"id": "same-source-id", "summary": "Private synthetic calendar title",
             "start": {"date": "2025-01-01"}, "end": {"date": "2025-01-02"}}
    for calendar in ("calendar-a", "calendar-b"):
        sync_calendar(config, "alias-a", calendar, lambda *args, **kwargs: {
            "items": [event], "nextSyncToken": "fixture",
        })

    plaud.sync_plaud(config)
    with closing(sqlite3.connect(config["storage"]["database"])) as db:
        assert db.execute("SELECT count(*) FROM events").fetchone() == (0,)
        config["plaud"]["recording_ids"].append(OTHER)
        config["plaud"]["calendar_records"] = {
            key: ["alias-a", "calendar-b", "same-source-id"] for key in (RECORDING, OTHER)
        }
        plaud.sync_plaud(config)
        plaud.sync_plaud(config)
        link, = db.execute("SELECT id FROM events").fetchone()
        rows = db.execute("SELECT source, channel_id, event_id FROM records ORDER BY id").fetchall()
        assert rows[:2] == [("calendar", "calendar-a", None), ("calendar", "calendar-b", link)]
        assert len(rows) == 4 and all(row[2] == link for row in rows[2:])
        assert db.execute("SELECT title FROM events").fetchone() == (None,)
        query = Query(config)
        response = query.search("transcriptfixture", target="body", source="plaud")
        assert "Private synthetic calendar title" not in json.dumps(response)

        config["calendar"]["accounts"]["alias-a"] = ["calendar-a"]
        calls_before = len(calls)
        with pytest.raises(LocalCommandError, match="missing or is not authorized"):
            plaud.sync_plaud(config)
        assert len(calls) == calls_before
        assert db.execute("SELECT DISTINCT event_id FROM records WHERE source='plaud'").fetchall() == [(None,)]
        assert db.execute("SELECT event_id FROM records WHERE source='calendar' ORDER BY id").fetchall() == [(None,), (link,)]
        assert query.search("transcriptfixture", target="body")["total"] == 1

        config["calendar"]["accounts"]["alias-a"].append("calendar-b")
        with db:
            db.execute("UPDATE allow_list SET local_storage=0 WHERE target=?", ('["alias-a","calendar-b"]',))
        with pytest.raises(LocalCommandError, match="missing or is not authorized"):
            plaud.sync_plaud(config)
        assert len(calls) == calls_before


def test_linked_event_times_follow_calendar_edits_and_repair_existing_links(config, cli):
    _, outputs = cli
    outputs[RECORDING] = b"transcriptfixture"
    config["calendar"] = {"accounts": {"alias-a": ["calendar-a"]}}
    config["plaud"]["calendar_records"] = {RECORDING: ["alias-a", "calendar-a", "fixture"]}
    event = {"id": "fixture", "start": {"date": "2025-01-01"}, "end": {"date": "2025-01-02"}}
    sync_calendar(config, "alias-a", "calendar-a", lambda *args, **kwargs: {
        "items": [event], "nextSyncToken": "first",
    })
    plaud.sync_plaud(config)
    with closing(sqlite3.connect(config["storage"]["database"])) as db:
        linked, = db.execute("SELECT id FROM events").fetchone()
        with db:
            unrelated = db.execute("INSERT INTO events(starts_at, ends_at) VALUES ('start', 'end')").lastrowid
        revised = event | {"start": {"dateTime": "2025-01-03T10:00:00+09:00"},
                           "end": {"dateTime": "2025-01-03T11:00:00+09:00"}}
        sync_calendar(config, "alias-a", "calendar-a", lambda *args, **kwargs: {
            "items": [revised], "nextSyncToken": "second",
        })
        times = "SELECT starts_at, ends_at FROM events WHERE id=?"
        expected = ("2025-01-03T01:00:00.000000+00:00", "2025-01-03T02:00:00.000000+00:00")
        assert db.execute(times, (linked,)).fetchone() == expected
        with db:
            db.execute("UPDATE events SET starts_at=?, ends_at=NULL WHERE id=?", ("stale", linked))
        plaud.sync_plaud(config)
        assert db.execute(times, (linked,)).fetchone() == expected
        assert db.execute(times, (unrelated,)).fetchone() == ("start", "end")
        assert db.execute("SELECT DISTINCT event_id FROM records").fetchall() == [(linked,)]


def test_plaud_has_no_external_rank_metadata_or_embedding_impact(config, cli):
    _, outputs = cli
    config["plaud"]["recording_ids"] = []
    config["storage"]["database"].touch()
    plaud.sync_plaud(config)
    with closing(sqlite3.connect(config["storage"]["database"])) as db, db:
        db.execute("INSERT INTO allow_list VALUES ('discord', 'fixture', 1, 1)")
        for body in ("sharedfixture", "sharedfixture sharedfixture"):
            record = db.execute("""
                INSERT INTO records(source, account, source_id, kind, created_at, fetched_at, body,
                                    original_ref, channel_id, fingerprint)
                VALUES ('discord', 'fixture', ?, 'message', '2025-01-01', '', ?, '', 'channel', '')
            """, (body, body)).lastrowid
            chunk = db.execute("""
                INSERT INTO chunks(first_record_id, starts_at, ends_at, body) VALUES (?, '', '', ?)
            """, (record, body)).lastrowid
            db.execute("INSERT INTO chunk_records VALUES (?, ?)", (chunk, record))
            db.execute("INSERT INTO chunk_fts(rowid, body) VALUES (?, ?)", (chunk, body))
        rank = "SELECT rowid, rank FROM chunk_fts WHERE chunk_fts MATCH 'sharedfixture'"
        rank_before = db.execute(rank).fetchall()

    external = Query(config, default_external=True)
    requests = [("sharedfixture", mode) for mode in ("fts", "hybrid", "vector")] + [("sh", "fts"), ("", "fts")]
    before = [external.search(term, mode=mode) for term, mode in requests]
    count_before = external.count("source")
    config["plaud"]["recording_ids"] = [RECORDING]
    outputs[RECORDING] = b"sharedfixture secretfixture"
    plaud.sync_plaud(config)
    local = Query(config)
    hit, = local.search("secretfixture", target="body")["items"]
    with closing(sqlite3.connect(config["storage"]["database"])) as db, db:
        record, = db.execute("SELECT id FROM records WHERE source='plaud'").fetchone()
        db.execute("INSERT INTO allow_list VALUES ('plaud', 'local', 1, 0)")
        assert db.execute(rank).fetchall() == rank_before
        assert awaiting_embeddings(db, None) == 2
    assert [external.search(term, mode=mode) for term, mode in requests] == before
    assert external.count("source") == count_before
    with closing(sqlite3.connect(config["storage"]["database"])) as db, db:
        db.execute("UPDATE allow_list SET external_ai=1 WHERE source='plaud'")
    assert external.get([hit["id"], f"r:{record}"]) == {"items": [], "has_more": False}
    assert local.search("secretfixture", mode="fts", _include_articles=False)["total"] == 0
    assert local.search("secretfixture", mode="vector", source="plaud")["total"] == 0
    with closing(sqlite3.connect(config["storage"]["database"])) as db:
        build_word_index(db)
        assert db.execute("SELECT rowid FROM word_fts WHERE word_fts MATCH 'secretfixture'").fetchall() == []
