import sqlite3
from contextlib import closing

import pytest

from sack_knowledge.__main__ import main
from sack_knowledge.calendar import CalendarSyncTokenExpired, apply_calendar_permissions, sync_calendar
from sack_knowledge.errors import LocalCommandError
from sack_knowledge.query import Query


@pytest.fixture
def config(tmp_path):
    return {
        "storage": {"database": tmp_path / "knowledge.sqlite", "query_log": tmp_path / "query.jsonl"},
        "calendar": {"accounts": {"account-a": ["calendar-a", "calendar-b"], "account-b": ["calendar-a"]}},
        "limits": {"search": 2000, "get": 6000, "count": 2000},
    }


def event(title, identifier="shared-id"):
    return {"id": identifier, "summary": title,
            "start": {"date": "2026-12-23"}, "end": {"date": "2026-12-24"}}


def sync(config, *pages, account="account-a", calendar="calendar-a"):
    calls = []
    responses = iter(pages)

    def list_events(account, **params):
        calls.append((account, params))
        page = next(responses)
        if isinstance(page, Exception):
            raise page
        return page

    sync_calendar(config, account, calendar, list_events)
    assert len(calls) == len(pages)
    return calls


def search(config, term):
    return Query(config).search(term, source="calendar", target="body")


def test_opt_in_required_before_access(config):
    with pytest.raises(LocalCommandError, match="explicit"):
        sync_calendar(config, "account-b", "calendar-b", lambda *args, **kwargs: pytest.fail("unexpected request"))


def test_pagination_edits_idempotence_cancellation_and_external_visibility(config):
    calls = sync(config, {"items": [event("before edit")], "nextPageToken": "p"},
                 {"items": [event("cancel this", "cancel-id")], "nextSyncToken": "one"})
    request = {"calendarId": "calendar-a", "showDeleted": True, "singleEvents": False}
    assert calls == [("account-a", request), ("account-a", request | {"pageToken": "p"})]
    assert search(config, "before edit")["total"] == 1
    calls = sync(config, {"items": [event("after edit")], "nextPageToken": "p"},
                 {"items": [{"id": "cancel-id", "status": "cancelled"}], "nextSyncToken": "two"})
    assert calls == [("account-a", request | {"syncToken": "one"}),
                     ("account-a", request | {"syncToken": "one", "pageToken": "p"})]
    assert search(config, "before edit")["total"] == search(config, "cancel this")["total"] == 0
    hit = search(config, "after edit")["items"][0]
    calls = sync(config, {"items": [event("after edit")], "nextSyncToken": "three"})
    assert calls[0][1]["syncToken"] == "two"
    assert search(config, "after edit")["items"] == [hit]
    with closing(sqlite3.connect(config["storage"]["database"])) as db, db:
        db.execute("UPDATE allow_list SET external_ai=1 WHERE source='calendar'")
    external = Query(config, default_external=True)
    assert external.search("after edit", target="body")["total"] == 0
    assert external.get([hit["id"]])["items"] == []
    assert external.count("source")["items"] == []


def test_410_replaces_only_selected_account_and_calendar(config):
    sync(config, {"items": [event("replace stale")], "nextSyncToken": "old"})
    sync(config, {"items": [event("other calendar")], "nextSyncToken": "calendar-token"}, calendar="calendar-b")
    sync(config, {"items": [event("other account")], "nextSyncToken": "account-token"}, account="account-b")
    calls = sync(config, {"items": [event("discard delta")], "nextPageToken": "p"},
                 CalendarSyncTokenExpired("sensitive details"),
                 {"items": [event("full replacement", "new-id")], "nextSyncToken": "new"})
    assert calls[1][1]["syncToken"] == "old"
    assert "syncToken" not in calls[2][1] and "pageToken" not in calls[2][1]
    assert search(config, "replace stale")["total"] == search(config, "discard delta")["total"] == 0
    assert search(config, "full replacement")["total"] == search(config, "other calendar")["total"] == 1
    assert search(config, "other account")["total"] == 1
    assert sync(config, {"nextSyncToken": "done"}, account="account-b")[0][1]["syncToken"] == "account-token"
    assert sync(config, {"nextSyncToken": "done"}, calendar="calendar-b")[0][1]["syncToken"] == "calendar-token"
    assert sync(config, {"nextSyncToken": "done"})[0][1]["syncToken"] == "new"


@pytest.mark.parametrize("expired", [False, True])
def test_partial_failure_keeps_index_and_token(config, expired):
    sync(config, {"items": [event("keep old")], "nextSyncToken": "old"})
    pages = [CalendarSyncTokenExpired()] if expired else []
    pages.extend([{"items": [event("failed change")], "nextPageToken": "p"}, RuntimeError("secret marker")])
    with pytest.raises(LocalCommandError, match=r"^Calendar events\.list failed$") as error:
        sync(config, *pages)
    assert error.value.__context__ is None
    assert search(config, "keep old")["total"] == 1
    assert search(config, "failed change")["total"] == 0
    assert sync(config, {"nextSyncToken": "done"})[0][1]["syncToken"] == "old"


def test_invalid_event_rolls_back_prior_writes(config):
    sync(config, {"items": [event("keep old")], "nextSyncToken": "old"})
    with pytest.raises(LocalCommandError, match="Invalid Calendar event"):
        sync(config, {"items": [event("failed edit"), {"id": "invalid"}], "nextSyncToken": "bad"})
    assert search(config, "keep old")["total"] == 1
    assert search(config, "failed edit")["total"] == 0
    assert sync(config, {"nextSyncToken": "done"})[0][1]["syncToken"] == "old"


def test_timed_event_without_offset_uses_event_timezone(config):
    meeting = event("timed meeting") | {
        "start": {"dateTime": "2026-12-23T09:00:00", "timeZone": "Asia/Tokyo"},
        "end": {"dateTime": "2026-12-23T01:00:00Z"},
    }
    sync(config, {"items": [meeting], "nextSyncToken": "first"})
    assert search(config, "timed meeting")["items"][0]["datetime"] == "2026-12-23T00:00:00.000000+00:00"


def test_offline_permissions_move_legacy_shared_postings(config):
    sync(config, {"items": [event("legacy meeting")], "nextSyncToken": "old"})
    hit = search(config, "legacy meeting")["items"][0]
    with closing(sqlite3.connect(config["storage"]["database"])) as db, db:
        db.execute("INSERT INTO chunk_fts(rowid, body) SELECT rowid, body FROM calendar_fts")
        db.execute("DROP TABLE calendar_fts")

    apply_calendar_permissions(config)
    assert search(config, "legacy meeting")["items"] == [hit]
    with closing(sqlite3.connect(config["storage"]["database"])) as db:
        assert db.execute("SELECT rowid FROM chunk_fts WHERE chunk_fts MATCH 'legacy'").fetchall() == []
        assert db.execute("SELECT count(*) FROM calendar_fts WHERE calendar_fts MATCH 'legacy'").fetchone() == (1,)
    assert sync(config, {"nextSyncToken": "new"})[0][1]["syncToken"] == "old"


def test_offline_permissions_cli_removes_final_target_and_restores_local_access(config, tmp_path, monkeypatch):
    config["calendar"]["accounts"] = {"account-a": ["calendar-a"]}
    sync(config, {"items": [event("retained meeting")], "nextSyncToken": "old"})
    query = Query(config)
    hit = search(config, "retained meeting")["items"][0]
    settings = tmp_path / "config.toml"
    storage = f'[storage]\ndatabase = "{config["storage"]["database"]}"\n'
    monkeypatch.setattr("sys.argv", ["sack_knowledge", "--config", str(settings), "calendar-permissions"])

    settings.write_text(storage + "[calendar.accounts]\n")
    assert main() == 0
    assert query.get([hit["id"]])["items"] == []
    assert query.count("source", source="calendar")["items"] == []
    assert search(config, "retained meeting")["total"] == 0

    settings.write_text(storage + '[calendar.accounts]\naccount-a = ["calendar-a"]\n')
    assert main() == 0
    assert query.get([hit["id"]])["items"][0]["title"] == "retained meeting"
    assert query.count("source", source="calendar")["items"] == [{"key": "calendar", "label": "calendar", "count": 1}]
    assert search(config, "retained meeting")["items"] == [hit]
    assert sync(config, {"nextSyncToken": "new"})[0][1]["syncToken"] == "old"


def test_revocation_persists_when_target_is_rejected_or_fetch_fails(config):
    sync(config, {"items": [event("revoked event")], "nextSyncToken": "old"})
    config["calendar"]["accounts"] = {}
    with pytest.raises(LocalCommandError, match="explicit"):
        sync_calendar(config, "account-a", "calendar-a", lambda *args, **kwargs: pytest.fail("unexpected request"))
    assert search(config, "revoked event")["total"] == 0

    config["calendar"]["accounts"] = {"account-a": ["calendar-a"]}
    apply_calendar_permissions(config)
    config["calendar"]["accounts"] = {"account-a": ["calendar-b"]}
    visible_during_fetch = []

    def fail(account, **params):
        visible_during_fetch.append(search(config, "revoked event")["total"])
        raise RuntimeError("request failed")

    with pytest.raises(LocalCommandError, match="events.list failed"):
        sync_calendar(config, "account-a", "calendar-b", fail)
    assert visible_during_fetch == [0]
    assert search(config, "revoked event")["total"] == 0


@pytest.mark.parametrize("change", ["competing-sync", "revoke", "re-enable"])
def test_sync_discards_response_if_permissions_or_state_change_during_fetch(config, change):
    sync(config, {"items": [event("current meeting")], "nextSyncToken": "old"})

    def list_events(account, **params):
        assert params["syncToken"] == "old"
        if change == "competing-sync":
            sync(config, {"items": [event("newer meeting")], "nextSyncToken": "newer"})
        else:
            apply_calendar_permissions(config | {"calendar": {"accounts": {}}})
            if change == "re-enable":
                apply_calendar_permissions(config)
        return {"items": [event("stale meeting")], "nextSyncToken": "stale"}

    with pytest.raises(LocalCommandError, match="changed during fetch"):
        sync_calendar(config, "account-a", "calendar-a", list_events)
    assert search(config, "stale meeting")["total"] == 0
    assert search(config, "current meeting")["total"] == int(change == "re-enable")
    assert search(config, "newer meeting")["total"] == int(change == "competing-sync")
    assert sync(config, {"nextSyncToken": "done"})[0][1]["syncToken"] == (
        "newer" if change == "competing-sync" else "old"
    )


def test_legacy_database_stops_pagination_after_revoke_and_regrant(config):
    sync(config, {"items": [event("current meeting")], "nextSyncToken": "old"})
    database = config["storage"]["database"]
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("ALTER TABLE allow_list DROP COLUMN permission_revision")

    target = '["account-a","calendar-a"]'

    def revision():
        with closing(sqlite3.connect(database)) as db:
            return db.execute("""
                SELECT permission_revision FROM allow_list WHERE source='calendar' AND target=?
            """, (target,)).fetchone()[0]

    def list_events(account, **params):
        assert "pageToken" not in params
        assert params["syncToken"] == "old"
        assert revision() == 0
        apply_calendar_permissions(config | {"calendar": {"accounts": {}}})
        apply_calendar_permissions(config)
        assert revision() == 2
        return {"items": [event("stale meeting")], "nextPageToken": "next"}

    with pytest.raises(LocalCommandError, match="changed during fetch"):
        sync_calendar(config, "account-a", "calendar-a", list_events, apply_config=False)
    assert search(config, "current meeting")["total"] == 1
    assert search(config, "stale meeting")["total"] == 0
    assert sync(config, {"nextSyncToken": "done"})[0][1]["syncToken"] == "old"
    assert revision() == 2
