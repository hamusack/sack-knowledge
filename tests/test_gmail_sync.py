import base64
import sqlite3
from contextlib import closing

import pytest

from sack_knowledge.backup import stage_database
from sack_knowledge.errors import LocalCommandError
from sack_knowledge.gmail_sync import (
    GmailNotFound,
    apply_gmail_permissions,
    sync_gmail as sync,
)
from sack_knowledge.query import Query


RAW = b"Subject: order confirmation\r\n\r\nreceipt 123\r\n-- \r\nsignature secret\r\n"


def raw_message(message_id, raw=RAW):
    return {
        "id": message_id,
        "threadId": "../synthetic-thread",
        "internalDate": "1704067200000",
        "raw": base64.urlsafe_b64encode(raw).decode(),
    }


def entry(history_id, *, added=(), deleted=()):
    return {
        "id": history_id,
        "messagesAdded": [{"message": {"id": key}} for key in added],
        "messagesDeleted": [{"message": {"id": key}} for key in deleted],
    }


class FixtureReader:
    def __init__(self):
        self.ids = ["one"]
        self.calls = []
        self.watermark = "10"

    def mailbox_history_id(self, account):
        self.calls.append(("watermark", account))
        return self.watermark

    def list_messages(self, account, **params):
        self.calls.append(("list", account, params))
        ids = self.ids[1:] if "pageToken" in params else self.ids[:1]
        page = {"messages": [{"id": key} for key in ids]}
        if len(self.ids) > 1 and "pageToken" not in params:
            page["nextPageToken"] = "list-next"
        return page

    def get_message(self, account, message_id, *, format):
        self.calls.append(("get", account, message_id, format))
        return raw_message(message_id)

    def list_history(self, account, **params):
        self.calls.append(("history", account, params))
        return {"historyId": self.watermark}


@pytest.fixture
def root(tmp_path):
    permit(tmp_path, {"sample": "personal"})
    return tmp_path


def config(root):
    return {
        "storage": {"database": root / "knowledge.sqlite3", "query_log": root / "query.jsonl"},
        "limits": {"search": 2000, "get": 6000, "count": 2000},
    }


def permit(root, accounts):
    apply_gmail_permissions(config(root) | {"gmail": {"accounts": accounts}})


def sync_gmail(root, account, reader):
    return sync(config(root), account, reader, root=root)


def search(root, term):
    return Query(config(root)).search(term, source="gmail", target="body")["items"]


def rows(root, sql):
    with closing(sqlite3.connect(config(root)["storage"]["database"])) as db:
        return db.execute(sql).fetchall()


def checkpoint(root):
    row = rows(root, "SELECT token FROM sync_state WHERE source='gmail' AND account='sample'")
    return row[0][0] if row else None


def test_full_sync_pages_provenance_and_original_bytes(root):
    reader = FixtureReader()
    reader.ids = ["../one", "two"]
    assert sync_gmail(root, "sample", reader) == {"full": True}
    assert ("list", "sample", {"includeSpamTrash": True, "pageToken": "list-next"}) in reader.calls
    assert ("get", "sample", "../one", "raw") in reader.calls
    matches = search(root, "receipt 123")
    assert len(matches) == 2
    assert rows(root, "SELECT source_id, channel_id FROM records ORDER BY source_id") == [
        ("../one", "../synthetic-thread"), ("two", "../synthetic-thread"),
    ]
    for match in matches:
        assert match["original_ref"].startswith("gmail/2024-01/")
        assert ".." not in match["original_ref"]
        assert (root / match["original_ref"]).read_bytes() == RAW
    assert search(root, "signature secret") == []
    assert search(root, "order confirmation") == matches
    assert sync_gmail(root, "sample", reader) == {"full": False}
    assert search(root, "receipt 123") == matches
    assert len(list(root.rglob("*.eml"))) == 2


def test_shared_query_and_backup_snapshot_keep_gmail_local(root):
    settings = config(root)
    external = Query(settings, default_external=True)
    before = external.search("receipt", target="body")
    sync_gmail(root, "sample", FixtureReader())
    hit, = search(root, "receipt")
    assert external.search("receipt", target="body") == before
    assert external.get([hit["id"]])["items"] == []
    assert external.count("source", source="gmail")["items"] == []
    assert rows(root, "SELECT count(*) FROM chunk_fts") == [(0,)]
    assert rows(root, "SELECT count(*) FROM gmail_fts") == [(1,)]
    assert not (root / "gmail.sqlite3").exists()
    snapshot = root / "snapshot.sqlite3"
    stage_database(settings["storage"]["database"], snapshot)
    restored = settings | {"storage": settings["storage"] | {"database": snapshot}}
    query = Query(restored)
    assert query.search("receipt", source="gmail", target="body")["items"] == [hit]
    assert "receipt 123" in query.get([hit["id"]])["items"][0]["body"]
    with closing(sqlite3.connect(snapshot)) as db:
        assert db.execute("SELECT token FROM sync_state WHERE source='gmail'").fetchone() == ("10",)


def test_explicit_permission_revocation_and_account_isolation(root):
    reader = FixtureReader()
    with pytest.raises(LocalCommandError, match="explicit personal"):
        sync_gmail(root, "other", reader)
    assert reader.calls == []
    with pytest.raises(LocalCommandError, match="whole personal"):
        permit(root, {"other": {"kind": "mixed", "labels": ["INBOX"]}})
    permit(root, {"sample": "personal", "../other": "personal"})
    sync_gmail(root, "sample", reader)
    sample, = search(root, "receipt")
    sync_gmail(root, "../other", reader)
    other, = [item for item in search(root, "receipt") if item["id"] != sample["id"]]
    assert sample["original_ref"] != other["original_ref"]
    local = Query(config(root))
    permit(root, {"../other": "personal"})
    assert search(root, "receipt") == [other]
    assert local.get([sample["id"]])["items"] == []
    assert local.count("source", source="gmail")["items"][0]["count"] == 1
    assert (root / sample["original_ref"]).read_bytes() == RAW


def test_paginated_history_applies_typed_changes_and_terminal_checkpoint(root):
    sync_gmail(root, "sample", FixtureReader())

    class Delta(FixtureReader):
        def list_history(self, account, **params):
            assert params["startHistoryId"] == "10"
            if "pageToken" not in params:
                return {"history": [entry("12", added=["two"])], "historyId": "100", "nextPageToken": "next"}
            assert params["pageToken"] == "next"
            deletion = entry("14", deleted=["one", "two"], added=["three"])
            deletion["messages"] = [{"id": "untyped"}]
            return {"history": [deletion], "historyId": "15"}

    assert sync_gmail(root, "sample", Delta()) == {"full": False}
    assert checkpoint(root) == "15"
    assert rows(root, "SELECT source_id, deleted FROM records ORDER BY source_id") == [
        ("one", 1), ("three", 0),
    ]
    assert len(search(root, "receipt")) == 1
    assert len(list(root.rglob("*.eml"))) == 2


def test_full_replays_changes_during_raw_fetch_after_stable_paginated_listing(root):
    class Moving(FixtureReader):
        def get_message(self, account, message_id, *, format):
            if message_id == "one":
                self.watermark = "12"
                raise GmailNotFound("sensitive response")
            return super().get_message(account, message_id, format=format)

        def list_history(self, account, **params):
            assert params == {"startHistoryId": "10"}
            return {"history": [entry("12", added=["new"], deleted=["one"])], "historyId": "12"}

    reader = Moving()
    reader.ids = ["one", "two"]
    sync_gmail(root, "sample", reader)
    assert [call[0] for call in reader.calls][:5] == ["watermark", "list", "list", "watermark", "get"]
    assert checkpoint(root) == "12"
    assert len(search(root, "receipt")) == 2
    assert rows(root, "SELECT source_id FROM records ORDER BY source_id") == [("new",), ("two",)]


@pytest.mark.parametrize("fallback", [False, True])
def test_full_rejects_shifted_page_that_skips_unchanged_unseen_message(root, fallback):
    if fallback:
        sync_gmail(root, "sample", FixtureReader())
    before = search(root, "receipt")
    original_files = set(root.rglob("*.eml"))

    class Shifted(FixtureReader):
        def list_messages(self, account, **params):
            page = super().list_messages(account, **params)
            if self.watermark == "20":
                # Offset pagination read a first, then a was deleted and b shifted behind the cursor.
                self.ids.remove("a")
                self.watermark = "21"
            return page

        def list_history(self, account, **params):
            if params["startHistoryId"] == "10":
                raise GmailNotFound()
            if params["startHistoryId"] == "20":
                return {"history": [entry("21", deleted=["a"])], "historyId": "21"}
            return super().list_history(account, **params)

        def get_message(self, account, message_id, *, format):
            if message_id not in self.ids:
                raise GmailNotFound()
            return super().get_message(account, message_id, format=format)

    reader = Shifted()
    reader.ids = ["a", "b", "c"]
    reader.watermark = "20"
    with pytest.raises(LocalCommandError, match="changed during paginated listing"):
        sync_gmail(root, "sample", reader)
    assert [call[0] for call in reader.calls].count("list") == 2
    assert not any(call[0] == "get" for call in reader.calls)
    assert set(root.rglob("*.eml")) == original_files
    assert checkpoint(root) == ("10" if fallback else None)
    assert search(root, "receipt") == before

    assert sync_gmail(root, "sample", reader) == {"full": True}
    assert checkpoint(root) == "21"
    assert rows(root, "SELECT source_id FROM records WHERE deleted=0 ORDER BY source_id") == [("b",), ("c",)]


def test_expired_later_history_page_discards_delta_and_reconciles_empty_mailbox(root):
    sync_gmail(root, "sample", FixtureReader())

    class Expired(FixtureReader):
        def get_message(self, account, message_id, *, format):
            raise GmailNotFound()

        def list_history(self, account, **params):
            if "pageToken" in params:
                raise GmailNotFound("private token")
            if params["startHistoryId"] == "10":
                return {"history": [entry("12", added=["abandoned"])], "nextPageToken": "next"}
            return {"historyId": "20"}

    reader = Expired()
    reader.ids = []
    reader.watermark = "20"
    assert sync_gmail(root, "sample", reader) == {"full": True}
    assert checkpoint(root) == "20"
    assert rows(root, "SELECT source_id, deleted FROM records") == [("one", 1)]
    assert search(root, "receipt") == []


def test_full_fallback_checks_current_presence_before_deleting_unlisted_record(root):
    sync_gmail(root, "sample", FixtureReader())
    before = search(root, "receipt")

    class Omitted(FixtureReader):
        def list_history(self, account, **params):
            if params["startHistoryId"] == "10":
                raise GmailNotFound()
            return super().list_history(account, **params)

    reader = Omitted()
    reader.ids = []
    reader.watermark = "20"
    assert sync_gmail(root, "sample", reader) == {"full": True}
    assert ("get", "sample", "one", "raw") in reader.calls
    assert search(root, "receipt") == before


def test_partial_fetch_preserves_previous_checkpoint_and_records(root):
    sync_gmail(root, "sample", FixtureReader())
    before = search(root, "receipt")

    class Partial(FixtureReader):
        def list_history(self, account, **params):
            return {"history": [entry("12", added=["two", "three"], deleted=["one"])], "historyId": "12"}

        def get_message(self, account, message_id, *, format):
            if message_id == "three" and self.watermark == "10":
                raise RuntimeError("private token and message")
            return super().get_message(account, message_id, format=format)

    reader = Partial()
    with pytest.raises(LocalCommandError, match="^Gmail adapter request failed$") as failure:
        sync_gmail(root, "sample", reader)
    assert failure.value.__context__ is None
    assert search(root, "receipt") == before
    assert checkpoint(root) == "10"
    reader.watermark = "12"
    sync_gmail(root, "sample", reader)
    assert checkpoint(root) == "12"
    assert len(list(root.rglob("*.eml"))) == 3


@pytest.mark.parametrize("change", ["revoke", "revoke-and-enable", "competing-sync"])
def test_concurrent_local_changes_prevent_stale_publication(root, change):
    class Changed(FixtureReader):
        def get_message(self, account, message_id, *, format):
            if change == "competing-sync":
                sync_gmail(root, account, FixtureReader())
            else:
                permit(root, {})
                if change == "revoke-and-enable":
                    permit(root, {account: "personal"})
            return super().get_message(account, message_id, format=format)

    reader = Changed()
    reader.ids = ["one", "two"]
    with pytest.raises(LocalCommandError, match="changed during fetch"):
        sync_gmail(root, "sample", reader)
    count = 1 if change == "competing-sync" else 0
    assert len(list(root.rglob("*.eml"))) == count
    assert [call[0] for call in reader.calls].count("get") == 1
    assert len(search(root, "receipt")) == count
    assert checkpoint(root) == ("10" if count else None)


def test_symlinked_archive_directory_is_rejected(root):
    outside = root / "elsewhere"
    outside.mkdir()
    (root / "gmail").symlink_to(outside, target_is_directory=True)
    with pytest.raises(LocalCommandError, match="^Gmail local storage failed$"):
        sync_gmail(root, "sample", FixtureReader())
    assert list(outside.iterdir()) == []
    assert checkpoint(root) is None


def test_full_retry_never_overwrites_a_conflicting_original(root):
    sync_gmail(root, "sample", FixtureReader())
    original, = root.rglob("*.eml")
    original.write_bytes(b"collision fixture")

    class Expired(FixtureReader):
        def list_history(self, account, **params):
            raise GmailNotFound()

    with pytest.raises(LocalCommandError, match="Gmail original file collision"):
        sync_gmail(root, "sample", Expired())
    assert original.read_bytes() == b"collision fixture"
    assert checkpoint(root) == "10"


def test_expired_history_cannot_regress_checkpoint(root):
    sync_gmail(root, "sample", FixtureReader())
    before = search(root, "receipt")

    class Stale(FixtureReader):
        def list_history(self, account, **params):
            raise GmailNotFound()

    reader = Stale()
    reader.watermark = "9"
    with pytest.raises(LocalCommandError, match="Regressing Gmail checkpoint"):
        sync_gmail(root, "sample", reader)
    assert checkpoint(root) == "10"
    assert search(root, "receipt") == before


def test_full_sync_fails_safely_when_history_expires_during_listing(root):
    class Moving(FixtureReader):
        def list_messages(self, account, **params):
            self.watermark = str(int(self.watermark) + 1)
            return super().list_messages(account, **params)

        def list_history(self, account, **params):
            raise GmailNotFound()

    reader = Moving()
    with pytest.raises(LocalCommandError, match="could not establish a checkpoint"):
        sync_gmail(root, "sample", reader)
    assert [call[0] for call in reader.calls].count("list") == 1
    assert checkpoint(root) is None
    assert search(root, "receipt") == []


@pytest.mark.parametrize("page", [
    {"nextPageToken": "loop"},
    {"history": [entry("12", added=["one"])], "historyId": "11"},
    {"history": [entry("10")], "historyId": "12"},
    {"history": [{"id": "12", "messagesDeleted": [{"message": {}}]}], "historyId": "12"},
])
def test_invalid_history_never_advances_checkpoint(root, page):
    sync_gmail(root, "sample", FixtureReader())

    class Invalid(FixtureReader):
        def list_history(self, account, **params):
            return page

    with pytest.raises(LocalCommandError):
        sync_gmail(root, "sample", Invalid())
    assert checkpoint(root) == "10"
