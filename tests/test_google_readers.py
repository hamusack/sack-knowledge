import base64
import io
import json
import sqlite3
import traceback
from collections import deque
from contextlib import closing

import pytest

from sack_knowledge import google_readers
from sack_knowledge.calendar import CalendarSyncTokenExpired, apply_calendar_permissions, sync_calendar
from sack_knowledge.errors import LocalCommandError
from sack_knowledge.gmail_sync import GmailNotFound, apply_gmail_permissions, sync_gmail
from sack_knowledge.google_oauth import _store_binding
from sack_knowledge.google_readers import GoogleReadOnlyReader

ALIAS = "sample"
EMAIL = "owner@example.test"
TOKEN = "synthetic.test-bearer"
CALENDAR = "sample#holiday@group.calendar.google.com"
GMAIL = "gmail.googleapis.com"
CAL = "www.googleapis.com"
MAILBOX = "/gmail/v1/users/me"
EVENTS = "/calendar/v3/calendars/sample%23holiday%40group.calendar.google.com/events"
RAW = b"Subject: fixture mail\r\n\r\nfixture receipt\r\n"
PROFILE = {"emailAddress": "Owner@example.test", "historyId": "10"}


@pytest.fixture
def http(monkeypatch):
    replies = deque()
    calls = []

    class FakeHTTPSConnection:
        def __init__(self, host, *, timeout):
            assert timeout == 30
            self.host = host

        def set_debuglevel(self, level):
            assert level == 0

        def request(self, method, target, *, headers):
            assert method == "GET"
            assert headers == {"Accept": "application/json", "Authorization": f"Bearer {TOKEN}"}
            assert TOKEN not in target
            calls.append((self.host, target))

        def getresponse(self):
            reply = replies.popleft()
            if isinstance(reply, Exception):
                raise reply
            status, payload = reply
            response = io.BytesIO(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
            response.status = status
            response.reason = TOKEN
            response.headers = {"Location": f"https://elsewhere.example.test/{TOKEN}"}
            return response

        def close(self):
            pass

    monkeypatch.setattr(google_readers.http.client, "HTTPSConnection", FakeHTTPSConnection)
    yield replies, calls
    assert not replies


@pytest.fixture
def config(tmp_path):
    return {
        "storage": {"database": tmp_path / "fixture.sqlite3"},
        "gmail": {"accounts": {ALIAS: "personal"}},
        "calendar": {"accounts": {ALIAS: [CALENDAR]}},
    }


def reader():
    return GoogleReadOnlyReader(account_alias=ALIAS, expected_email=EMAIL, access_token=TOKEN)


def saved(config, source):
    with closing(sqlite3.connect(config["storage"]["database"])) as db:
        records = db.execute(
            "SELECT source_id, title, deleted FROM records WHERE source=? ORDER BY source_id", (source,)
        ).fetchall()
        token = db.execute("SELECT token FROM sync_state WHERE source=?", (source,)).fetchone()[0]
    return records, token


@pytest.mark.parametrize("source", ["gmail", "calendar"])
@pytest.mark.parametrize("problem", ["different-address", "different-token-account", "opaque-adapter"])
def test_python_sync_refuses_mismatch_with_enrolled_account(http, config, tmp_path, source, problem):
    replies, calls = http
    database = config["storage"]["database"]
    _store_binding(database, ALIAS, EMAIL)
    apply_gmail_permissions(config)
    if source == "calendar":
        apply_calendar_permissions(config)
    adapter = GoogleReadOnlyReader(account_alias=ALIAS, access_token=TOKEN,
                                  expected_email="other@example.test" if problem == "different-address" else EMAIL)
    list_events = adapter.list_events
    expected_calls = []
    message = "address does not match the stored account binding"
    if problem == "different-token-account":
        replies.append((200, PROFILE | {"emailAddress": "other@example.test"}))
        expected_calls.append((GMAIL, f"{MAILBOX}/profile"))
        message = "adapter request failed|events.list failed"
    elif problem == "opaque-adapter":
        adapter = object()
        message = "requires a GoogleReadOnlyReader"

        def list_events(*args, **kwargs):
            pytest.fail("unexpected fetch")

    with pytest.raises(LocalCommandError, match=message):
        if source == "gmail":
            sync_gmail(config, ALIAS, adapter, root=tmp_path)
        else:
            sync_calendar(config, ALIAS, CALENDAR, list_events)
    assert calls == expected_calls
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT * FROM records").fetchall() == []
        assert db.execute("SELECT * FROM sync_state").fetchall() == []
    assert not list(tmp_path.rglob("*.eml"))


def test_matching_enrolled_account_can_sync_through_python(http, config, tmp_path):
    replies, _ = http
    _store_binding(config["storage"]["database"], ALIAS, EMAIL)
    apply_gmail_permissions(config)
    apply_calendar_permissions(config)
    replies.extend([
        (200, PROFILE), (200, {}), (200, {"historyId": "11"}),
        (200, {"nextSyncToken": "calendar-token"}),
    ])
    adapter = GoogleReadOnlyReader(account_alias=ALIAS, expected_email=EMAIL.upper(), access_token=TOKEN)
    assert sync_gmail(config, ALIAS, adapter, root=tmp_path) == {"full": True}
    assert sync_calendar(config, ALIAS, CALENDAR, adapter.list_events) == {"full": True, "events": 0}
    assert saved(config, "gmail") == ([], "11")
    assert saved(config, "calendar") == ([], "calendar-token")


def test_bound_calendar_rejects_another_method_on_the_same_reader(http, config):
    _, calls = http
    _store_binding(config["storage"]["database"], ALIAS, EMAIL)
    with pytest.raises(LocalCommandError, match="requires a GoogleReadOnlyReader events method"):
        sync_calendar(config, ALIAS, CALENDAR, reader().mailbox_history_id)
    assert calls == []


def test_bound_python_calendar_sync_keeps_revocation_with_stale_config(http, config):
    _, calls = http
    _store_binding(config["storage"]["database"], ALIAS, EMAIL)
    apply_calendar_permissions(config)
    apply_calendar_permissions(config | {"calendar": {"accounts": {}}})
    with pytest.raises(LocalCommandError, match="explicit account and calendar permission"):
        sync_calendar(config, ALIAS, CALENDAR, reader().list_events)
    assert calls == []
    with closing(sqlite3.connect(config["storage"]["database"])) as db:
        assert db.execute("SELECT local_storage FROM allow_list WHERE source='calendar'").fetchall() == [(0,)]


def test_gmail_sync_uses_verified_rest_and_recovers_from_history_404(http, config, tmp_path):
    replies, calls = http
    replies.extend([
        (200, PROFILE),
        (200, {"messages": [{"id": "ab12"}], "nextPageToken": "a+/="}),
        (200, {"messages": [{"id": "ab34"}]}),
        (200, PROFILE),
        (200, {"id": "ab12", "threadId": "ab00", "internalDate": "1704067200000",
               "raw": base64.urlsafe_b64encode(RAW).decode()}),
        (404, {"message": TOKEN}),
        (200, {"nextPageToken": "history&next", "historyId": "11"}),
        (200, {"historyId": "12"}),
    ])
    apply_gmail_permissions(config)
    assert sync_gmail(config, ALIAS, reader(), root=tmp_path) == {"full": True}
    assert saved(config, "gmail") == ([("ab12", "fixture mail", 0)], "12")
    assert [entry.read_bytes() for entry in tmp_path.rglob("*.eml")] == [RAW]
    assert calls == [
        (GMAIL, f"{MAILBOX}/profile"),
        (GMAIL, f"{MAILBOX}/messages?includeSpamTrash=true"),
        (GMAIL, f"{MAILBOX}/messages?includeSpamTrash=true&pageToken=a%2B%2F%3D"),
        (GMAIL, f"{MAILBOX}/profile"),
        (GMAIL, f"{MAILBOX}/messages/ab12?format=raw"),
        (GMAIL, f"{MAILBOX}/messages/ab34?format=raw"),
        (GMAIL, f"{MAILBOX}/history?startHistoryId=10"),
        (GMAIL, f"{MAILBOX}/history?startHistoryId=10&pageToken=history%26next"),
    ]

    calls.clear()
    replies.extend([
        (200, PROFILE),
        (404, {}),
        (200, PROFILE | {"historyId": "20"}),
        (200, {}),
        (404, {}),
        (200, {"historyId": "21"}),
    ])
    assert sync_gmail(config, ALIAS, reader(), root=tmp_path) == {"full": True}
    assert saved(config, "gmail") == ([("ab12", "fixture mail", 1)], "21")
    assert calls[:3] == [
        (GMAIL, f"{MAILBOX}/profile"),
        (GMAIL, f"{MAILBOX}/history?startHistoryId=12"),
        (GMAIL, f"{MAILBOX}/profile"),
    ]


def test_calendar_sync_uses_verified_rest_and_recovers_from_sync_token_410(http, config):
    replies, calls = http
    event = {"id": "event", "summary": "fixture event",
             "start": {"date": "2024-01-01"}, "end": {"date": "2024-01-02"}}
    replies.extend([
        (200, PROFILE),
        (200, {"items": [event], "nextPageToken": "page=1"}),
        (200, {"nextSyncToken": "cursor+1"}),
        (200, PROFILE),
        (404, {}),
        (200, PROFILE),
        (410, {}),
        (200, {"nextSyncToken": "cursor+2"}),
    ])
    assert sync_calendar(config, ALIAS, CALENDAR, reader().list_events) == {"full": True, "events": 1}
    with pytest.raises(LocalCommandError, match="Calendar events.list failed"):
        sync_calendar(config, ALIAS, CALENDAR, reader().list_events)
    assert saved(config, "calendar") == ([("event", "fixture event", 0)], "cursor+1")
    assert sync_calendar(config, ALIAS, CALENDAR, reader().list_events) == {"full": True, "events": 0}
    assert saved(config, "calendar") == ([("event", "fixture event", 1)], "cursor+2")
    full = f"{EVENTS}?showDeleted=true&singleEvents=false"
    delta = f"{full}&syncToken=cursor%2B1"
    assert calls == [
        (GMAIL, f"{MAILBOX}/profile"), (CAL, full), (CAL, f"{full}&pageToken=page%3D1"),
        (GMAIL, f"{MAILBOX}/profile"), (CAL, delta),
        (GMAIL, f"{MAILBOX}/profile"), (CAL, delta), (CAL, full),
    ]


@pytest.mark.parametrize("profile", [
    {"emailAddress": "other@example.test"},
    {"emailAddress": "owner+other@example.test"},
    {"emailAddress": "owner@example.test\n"},
    {"emailAddress": 123},
    {},
])
def test_wrong_or_unusable_profile_blocks_both_services(http, profile):
    replies, calls = http
    replies.extend([(200, profile), (200, profile)])
    adapter = reader()
    with pytest.raises(LocalCommandError, match="does not match the expected address"):
        adapter.list_history(ALIAS, startHistoryId="10")
    with pytest.raises(LocalCommandError, match="does not match the expected address"):
        adapter.list_events(ALIAS, calendarId=CALENDAR)
    assert calls == [(GMAIL, f"{MAILBOX}/profile")] * 2


@pytest.mark.parametrize("method, account, params", [
    ("list_messages", "unconfigured", {}),
    ("list_messages", ALIAS, {"pageToken": "bad\r\n"}),
    ("get_message", ALIAS, {"message_id": "../ab12", "format": "raw"}),
    ("get_message", ALIAS, {"message_id": "ab12%2f", "format": "raw"}),
    ("get_message", ALIAS, {"message_id": "ab12", "format": "full"}),
    ("list_history", ALIAS, {"startHistoryId": "10&labelId=test"}),
    ("list_events", ALIAS, {"calendarId": "primary"}),
    ("list_events", ALIAS, {"calendarId": "https://elsewhere.example.test/events"}),
    ("list_events", ALIAS, {"calendarId": "abc%2Ftest"}),
])
def test_invalid_inputs_fail_before_network(http, method, account, params):
    with pytest.raises(LocalCommandError):
        getattr(reader(), method)(account, **params)
    assert http[1] == []


def test_invalid_bearer_fails_before_network(http):
    with pytest.raises(LocalCommandError, match="^Invalid Google OAuth access token$"):
        GoogleReadOnlyReader(account_alias=ALIAS, expected_email=EMAIL, access_token=f"{TOKEN}\r\n")
    assert http[1] == []


@pytest.mark.parametrize("alias", ["", " padded", "trailing "])
def test_invalid_configured_alias_fails_before_network(http, alias):
    with pytest.raises(LocalCommandError, match="^Invalid Google account alias$"):
        GoogleReadOnlyReader(account_alias=alias, expected_email=EMAIL, access_token=TOKEN)
    assert http[1] == []


@pytest.mark.parametrize("method, params, status, mapped", [
    ("mailbox_history_id", {}, 404, LocalCommandError),
    ("list_messages", {}, 404, LocalCommandError),
    ("get_message", {"message_id": "ab12", "format": "raw"}, 410, LocalCommandError),
    ("list_history", {"startHistoryId": "10"}, 404, GmailNotFound),
    ("list_events", {"calendarId": CALENDAR}, 410, LocalCommandError),
    ("list_events", {"calendarId": CALENDAR, "syncToken": "cursor"}, 410, CalendarSyncTokenExpired),
])
def test_status_translation_depends_on_endpoint_and_cursor(http, method, params, status, mapped):
    replies, _ = http
    if method != "mailbox_history_id":
        replies.append((200, PROFILE))
    replies.append((status, {"detail": TOKEN}))
    with pytest.raises(mapped) as caught:
        getattr(reader(), method)(ALIAS, **params)
    assert type(caught.value) is mapped
    assert TOKEN not in str(caught.value)


@pytest.mark.parametrize("reply", [
    (302, {"Location": f"https://elsewhere.example.test/{TOKEN}"}),
    (401, {"detail": TOKEN}),
    (403, {"detail": TOKEN}),
    (429, {"detail": TOKEN}),
    (503, {"detail": TOKEN}),
    (200, TOKEN.encode()),
    (200, [TOKEN]),
    (200, {"error": TOKEN}),
    TimeoutError(f"transport failure mentioning {TOKEN}"),
])
def test_errors_and_repr_are_redacted_and_redirects_stop(http, reply, capsys, caplog):
    replies, calls = http
    replies.append(reply)
    adapter = reader()
    with pytest.raises(LocalCommandError) as caught:
        adapter.list_messages(ALIAS)
    assert calls == [(GMAIL, f"{MAILBOX}/profile")]
    assert caught.value.__context__ is None
    for text in (repr(adapter), repr(adapter.list_events), repr(caught.value),
                 "".join(traceback.format_exception(caught.value)), caplog.text, *capsys.readouterr()):
        assert TOKEN not in text
        assert EMAIL.lower() not in text.lower()
