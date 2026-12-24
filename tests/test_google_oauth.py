import base64
import io
import json
import logging
import os
import sqlite3
import stat
import sys
from collections import deque
from contextlib import closing
from types import ModuleType, SimpleNamespace

import pytest

from sack_knowledge import __main__, google_oauth, google_readers

CLIENT = "synthetic.apps.googleusercontent.com"
SECRET = "synthetic-client-secret"
REFRESH = "synthetic-refresh"
ACCESS = "synthetic-access"
EMAIL = "owner@example.test"


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "local" / "google-oauth"
    directory.mkdir(mode=0o700, parents=True)
    directory.parent.chmod(0o700)
    client = directory / "desktop-client.json"
    client.write_text(json.dumps({"installed": {
        "client_id": CLIENT, "client_secret": SECRET,
        "auth_uri": "https://elsewhere.example.test/auth",
        "token_uri": "https://elsewhere.example.test/token",
        "redirect_uris": ["http://0.0.0.0"],
    }}))
    client.chmod(0o600)
    (directory.parent / "config.toml").write_text(
        '[storage]\ndatabase = "local/test.sqlite3"\n'
        f'[google.accounts]\nsample = "{EMAIL}"\n'
        '[gmail.accounts]\nsample = "personal"\n'
        '[calendar.accounts]\nsample = ["events@example.test"]\n'
    )
    return directory


def cli(monkeypatch, *arguments):
    monkeypatch.setattr(sys, "argv", ["sack-knowledge", *arguments])
    return __main__.main()


@pytest.fixture
def sdk(monkeypatch):
    stub = SimpleNamespace(enrollments=[], refreshes=deque(), credentials=None)

    class Adapter:
        def close(self):
            pass

        def send(self, request, **kwargs):
            assert kwargs["timeout"] == 30
            return SimpleNamespace(status_code=307, close=lambda: None)

    class Session:
        def __init__(self):
            self.adapters = {"http://": Adapter()}
            self.trust_env = True

        def mount(self, prefix, adapter):
            self.adapters[prefix] = adapter
            assert prefix == "https://"
            with pytest.raises(google_oauth.LocalCommandError, match="redirected"):
                adapter.send(SimpleNamespace(url=google_oauth._TOKEN_URI, method="POST"))
            with pytest.raises(google_oauth.LocalCommandError, match="Invalid"):
                adapter.send(SimpleNamespace(url="https://elsewhere.example.test", method="POST"))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    class InstalledAppFlow:
        def __init__(self):
            self.oauth2session = Session()

        @classmethod
        def from_client_config(cls, client, **options):
            assert client == {"installed": dict(client_id=CLIENT, client_secret=SECRET,
                                                auth_uri=google_oauth._AUTH_URI,
                                                token_uri=google_oauth._TOKEN_URI,
                                                redirect_uris=["http://127.0.0.1"])}
            assert options == {"scopes": (
                "https://www.googleapis.com/auth/gmail.readonly",
                "https://www.googleapis.com/auth/calendar.events.readonly",
            ), "autogenerate_code_verifier": True}
            return cls()

        def run_local_server(self, **options):
            assert self.oauth2session.trust_env is False
            assert "http://" not in self.oauth2session.adapters
            assert options["host"] == "127.0.0.1" and options["port"] == 0
            assert options["timeout_seconds"] == 180
            assert options["authorization_prompt_message"] is None
            assert options["access_type"] == "offline" and options["login_hint"] == EMAIL
            stub.enrollments.append(options)
            logging.getLogger("google_auth_oauthlib.flow").critical("callback code and state %s", SECRET)
            if isinstance(stub.credentials, Exception):
                raise stub.credentials
            return stub.credentials

    class Credentials:
        def __init__(self, *, token, refresh_token, token_uri, client_id, client_secret, scopes):
            assert token is None and token_uri == google_oauth._TOKEN_URI
            assert client_id == CLIENT and client_secret == SECRET and scopes == google_oauth._SCOPES
            self.token = token
            self.refresh_token = refresh_token
            self.valid = False
            self.expiry = None
            self.granted_scopes = None
            stub.active = self

        def refresh(self, request):
            assert request.session.trust_env is False
            reply = stub.refreshes.popleft()
            if isinstance(reply, Exception):
                raise reply
            self.token, self.refresh_token = reply
            self.valid = True
            self.expiry = object()

    stub.credentials = SimpleNamespace(token=ACCESS, refresh_token=REFRESH, valid=True,
                                       expiry=object(), granted_scopes=google_oauth._SCOPES)
    for name, members in {
        "google_auth_oauthlib.flow": {"InstalledAppFlow": InstalledAppFlow},
        "google.auth.transport.requests": {"Request": SimpleNamespace},
        "google.oauth2.credentials": {"Credentials": Credentials},
        "requests": {"Session": Session},
        "requests.adapters": {"HTTPAdapter": Adapter},
    }.items():
        module = ModuleType(name)
        vars(module).update(members)
        monkeypatch.setitem(sys.modules, name, module)
    yield stub
    assert not stub.refreshes


@pytest.fixture
def rest(monkeypatch, sdk):
    expected = deque()

    class Connection:
        def __init__(self, host, *, timeout):
            self.host = host

        def set_debuglevel(self, level):
            assert level == 0

        def request(self, method, target, *, headers):
            assert method == "GET"
            queue_host, path, token, self.payload = expected.popleft()
            assert self.host == queue_host and target.startswith(path)
            assert headers["Authorization"] == "Bearer " + token

        def getresponse(self):
            if callable(self.payload):
                self.payload = self.payload()
            response = io.BytesIO(json.dumps(self.payload).encode())
            response.status = 200
            return response

        def close(self):
            pass

    monkeypatch.setattr(google_readers.http.client, "HTTPSConnection", Connection)
    # The existing reader redacts even a fixture assertion. Check consumed entries too.
    yield expected
    assert not expected


def profile(token=ACCESS, email=EMAIL):
    return "gmail.googleapis.com", "/gmail/v1/users/me/profile", token, {"emailAddress": email, "historyId": "10"}


def enroll(monkeypatch, rest):
    rest.append(profile(email=EMAIL.upper()))
    assert cli(monkeypatch, "google-enroll", "sample") == 0


def test_cli_enroll_then_sync_gmail_and_calendar(desktop, monkeypatch, sdk, rest, capsys, caplog):
    enroll(monkeypatch, rest)
    grant = desktop / "grant-sample.json"
    state = grant.read_bytes()
    assert stat.S_IMODE(grant.stat().st_mode) == 0o600
    assert json.loads(state)["refresh_token"] == REFRESH
    assert ACCESS.encode() not in state and SECRET.encode() not in state
    with closing(sqlite3.connect(desktop.parent / "test.sqlite3")) as db:
        assert db.execute("SELECT * FROM google_account_bindings").fetchall() == [("sample", EMAIL)]
        assert db.execute("SELECT count(*) FROM records").fetchone() == (0,)
    assert cli(monkeypatch, "google-enroll", "sample") == 1
    assert len(sdk.enrollments) == 1 and grant.read_bytes() == state
    assert cli(monkeypatch, "gmail-permissions") == 0
    assert cli(monkeypatch, "calendar-permissions") == 0
    sdk.refreshes.extend([(ACCESS, REFRESH), (ACCESS, REFRESH)])
    raw = b"Subject: Synthetic email\r\n\r\nFixture body\r\n"
    event = {"id": "event", "summary": "Synthetic event",
             "start": {"date": "2024-01-01"}, "end": {"date": "2024-01-02"}}
    rest.extend([
        profile(), ("gmail.googleapis.com", "/gmail/v1/users/me/messages?", ACCESS, {"messages": [{"id": "m1"}]}),
        ("gmail.googleapis.com", "/gmail/v1/users/me/messages/m1?", ACCESS,
         {"id": "m1", "threadId": "t1", "internalDate": "1704067200000",
          "raw": base64.urlsafe_b64encode(raw).decode()}),
        ("gmail.googleapis.com", "/gmail/v1/users/me/history?", ACCESS, {"historyId": "11"}),
        profile(), ("www.googleapis.com", "/calendar/v3/calendars/events%40example.test/events?",
                    ACCESS, {"items": [event], "nextSyncToken": "synthetic-calendar-cursor"}),
    ])
    assert cli(monkeypatch, "sync", "gmail", "--account", "sample") == 0
    assert cli(monkeypatch, "sync", "calendar", "--account", "sample", "--calendar", "events@example.test") == 0
    captured = capsys.readouterr()
    assert all(value not in captured.out + captured.err + caplog.text for value in (ACCESS, REFRESH, SECRET, EMAIL))
    assert grant.read_bytes() == state
    with closing(sqlite3.connect(desktop.parent / "test.sqlite3")) as db:
        assert db.execute("SELECT source, title FROM records ORDER BY source").fetchall() == [
            ("calendar", "Synthetic event"), ("gmail", "Synthetic email"),
        ]
    assert [path.read_bytes() for path in desktop.parent.rglob("*.eml")] == [raw]


@pytest.mark.parametrize("problem", ["address", "scope", "declined"])
def test_failed_enrollment_writes_no_grant(desktop, monkeypatch, sdk, rest, capsys, problem):
    if problem == "address":
        rest.append(profile(email="other@example.test"))
    elif problem == "scope":
        sdk.credentials.granted_scopes = google_oauth._SCOPES[:1]
    else:
        sdk.credentials = RuntimeError(f"private callback: {SECRET}")
    assert cli(monkeypatch, "google-enroll", "sample") == 1
    assert not list(desktop.glob("grant-*"))
    assert SECRET not in capsys.readouterr().err
    assert not (desktop.parent / "test.sqlite3").exists()


@pytest.mark.parametrize("entry", ["symlink", "permissive", "hardlink"])
def test_unsafe_grant_blocks_enrollment(desktop, monkeypatch, sdk, entry):
    grant = desktop / "grant-sample.json"
    client = desktop / "desktop-client.json"
    if entry == "symlink":
        grant.symlink_to(client)
    elif entry == "hardlink":
        os.link(client, grant)
    else:
        grant.write_text("{}")
        grant.chmod(0o644)
    assert cli(monkeypatch, "google-enroll", "sample") == 1
    assert not sdk.enrollments


def test_unsafe_directory_and_alias_block_enrollment(desktop, monkeypatch, sdk):
    assert cli(monkeypatch, "google-enroll", "../desktop-client") == 1
    moved = desktop.with_name("other")
    desktop.rename(moved)
    desktop.symlink_to(moved, target_is_directory=True)
    assert cli(monkeypatch, "google-enroll", "sample") == 1
    assert not sdk.enrollments


def test_offline_revocation_is_not_reapplied(desktop, monkeypatch, rest):
    enroll(monkeypatch, rest)
    assert cli(monkeypatch, "gmail-permissions") == 0
    assert cli(monkeypatch, "calendar-permissions") == 0
    config = desktop.parent / "config.toml"
    original = config.read_text()
    config.write_text(original.replace('sample = "personal"', "").replace('sample = ["events@example.test"]', ""))
    assert cli(monkeypatch, "gmail-permissions") == 0
    assert cli(monkeypatch, "calendar-permissions") == 0
    config.write_text(original)
    assert cli(monkeypatch, "sync", "gmail", "--account", "sample") == 1
    assert cli(monkeypatch, "sync", "calendar", "--account", "sample", "--calendar", "events@example.test") == 1
    with closing(sqlite3.connect(desktop.parent / "test.sqlite3")) as db:
        assert db.execute("SELECT source, local_storage FROM allow_list ORDER BY source").fetchall() == [
            ("calendar", 0), ("gmail", 0),
        ]


def test_missing_grant_cannot_rebind_enrolled_alias(desktop, monkeypatch, sdk, rest):
    enroll(monkeypatch, rest)
    (desktop / "grant-sample.json").unlink()
    config = desktop.parent / "config.toml"
    original = config.read_text()
    config.write_text(original.replace(EMAIL, "other@example.test"))
    assert cli(monkeypatch, "google-enroll", "sample") == 1
    assert len(sdk.enrollments) == 1
    config.write_text(original)
    enroll(monkeypatch, rest)


def test_unbound_alias_with_existing_sync_state_fails_before_consent(desktop, monkeypatch, sdk):
    assert cli(monkeypatch, "gmail-permissions") == 0
    with closing(sqlite3.connect(desktop.parent / "test.sqlite3")) as db, db:
        db.execute("INSERT INTO sync_state(source, account, token) VALUES ('gmail', 'sample', '10')")
    assert cli(monkeypatch, "google-enroll", "sample") == 1
    assert not sdk.enrollments


def test_renew_only_replaces_grant_after_verified_consent(desktop, monkeypatch, sdk, rest):
    enroll(monkeypatch, rest)
    grant = desktop / "grant-sample.json"
    original = grant.read_bytes()
    sdk.credentials.token = "new-access"
    sdk.credentials.refresh_token = "new-refresh"
    rest.append(profile("new-access", email="other@example.test"))
    assert cli(monkeypatch, "google-enroll", "sample", "--renew") == 1
    assert grant.read_bytes() == original
    rest.append(profile("new-access"))
    assert cli(monkeypatch, "google-enroll", "sample", "--renew") == 0
    assert json.loads(grant.read_bytes())["refresh_token"] == "new-refresh"


@pytest.mark.parametrize("published", [False, True])
def test_first_grant_can_resume_after_publication_is_interrupted(desktop, monkeypatch, rest, published):
    grant = desktop / "grant-sample.json"
    link = os.link

    def interrupt(source, name, **options):
        assert os.stat(source).st_nlink == 0
        if published:
            link(source, name, **options)
            assert grant.stat().st_nlink == 1
        raise KeyboardInterrupt

    rest.append(profile())
    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(os, "link", interrupt)
        cli(monkeypatch, "google-enroll", "sample")

    assert not list(desktop.glob(".grant-*"))
    assert grant.exists() == published
    rest.append(profile())
    options = ["--renew"] if published else []
    assert cli(monkeypatch, "google-enroll", "sample", *options) == 0
    assert grant.stat().st_nlink == 1
    assert json.loads(grant.read_bytes())["refresh_token"] == REFRESH


@pytest.mark.parametrize("symlink", [False, True])
def test_first_publication_never_replaces_a_late_destination(desktop, monkeypatch, rest, symlink):
    grant = desktop / "grant-sample.json"
    other = desktop / "other"
    other.write_bytes(b"keep this")
    link = os.link

    def occupy(source, name, **options):
        if symlink:
            grant.symlink_to(other)
        else:
            grant.write_bytes(other.read_bytes())
        link(source, name, **options)

    rest.append(profile())
    monkeypatch.setattr(os, "link", occupy)
    assert cli(monkeypatch, "google-enroll", "sample") == 1
    assert grant.is_symlink() == symlink
    assert grant.read_bytes() == other.read_bytes() == b"keep this"
    assert not list(desktop.glob(".grant-*"))


def test_long_sync_refreshes_and_checks_identity_before_rotating_grant(desktop, monkeypatch, sdk, rest):
    enroll(monkeypatch, rest)
    grant = desktop / "grant-sample.json"
    assert cli(monkeypatch, "calendar-permissions") == 0
    sdk.refreshes.extend([(ACCESS, REFRESH), ("updated-access", "rotated-refresh")])

    def first_page():
        sdk.active.valid = False
        return {"nextPageToken": "page-two"}

    calendar = ("www.googleapis.com", "/calendar/v3/calendars/events%40example.test/events?")
    rest.extend([
        profile(), (*calendar, ACCESS, first_page),
        profile("updated-access"), profile("updated-access"),
        (*calendar, "updated-access", {"nextSyncToken": "complete"}),
    ])
    assert cli(monkeypatch, "sync", "calendar", "--account", "sample", "--calendar", "events@example.test") == 0
    assert json.loads(grant.read_bytes())["refresh_token"] == "rotated-refresh"
    assert stat.S_IMODE(grant.stat().st_mode) == 0o600


@pytest.mark.parametrize("problem", ["wrong-address", "revoked", "changed-binding"])
def test_sync_failure_preserves_grant_and_saves_no_checkpoint(desktop, monkeypatch, sdk, rest, problem):
    enroll(monkeypatch, rest)
    assert cli(monkeypatch, "gmail-permissions") == 0
    grant = desktop / "grant-sample.json"
    original = grant.read_bytes()
    if problem == "wrong-address":
        sdk.refreshes.append((ACCESS, "wrong-refresh"))
        rest.append(profile(email="other@example.test"))
    elif problem == "revoked":
        sdk.refreshes.append(RuntimeError(f"invalid grant: {REFRESH}"))
    else:
        config = desktop.parent / "config.toml"
        config.write_text(config.read_text().replace(EMAIL, "other@example.test"))
        assert cli(monkeypatch, "google-enroll", "sample", "--renew") == 1
    assert cli(monkeypatch, "sync", "gmail", "--account", "sample") == 1
    assert grant.read_bytes() == original
    with closing(sqlite3.connect(desktop.parent / "test.sqlite3")) as db:
        assert db.execute("SELECT * FROM sync_state").fetchall() == []


def test_missing_oauth_dependency_returns_setup_message(desktop, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "google_auth_oauthlib.flow", None)
    assert cli(monkeypatch, "google-enroll", "sample") == 1
    assert "optional Google OAuth extra" in capsys.readouterr().err


@pytest.mark.parametrize("arguments", [
    ("sync", "gmail"), ("sync", "calendar", "--account", "sample"),
    ("sync", "discord", "--account", "sample"),
])
def test_cli_requires_explicit_valid_target_arguments(monkeypatch, arguments):
    with pytest.raises(SystemExit) as error:
        cli(monkeypatch, *arguments)
    assert error.value.code == 2
