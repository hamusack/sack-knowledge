"""Desktop enrollment and explicit local Google sync."""

import fcntl
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path

from .calendar import allowed_targets, sync_calendar
from .errors import LocalCommandError
from .gmail_sync import sync_gmail
from .google_readers import GoogleReadOnlyReader, _BEARER, _CALENDAR_ID, _EMAIL, _matches
from .query import encode
from .visibility import google_account_binding

_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URI = "https://oauth2.googleapis.com/token"
_SCOPES = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.events.readonly",
)
_DIRECTORY = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
_ALIAS = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_CLIENT_ID = re.compile(r"[A-Za-z0-9_-]+\.apps\.googleusercontent\.com")


def _expected_email(config, account):
    if not _matches(account, _ALIAS):
        raise LocalCommandError("Invalid Google OAuth account alias")
    accounts = config.get("google", {}).get("accounts", {})
    email = accounts.get(account) if isinstance(accounts, dict) else None
    if not _matches(email, _EMAIL):
        raise LocalCommandError("Configure the expected address for this Google account first")
    return email.lower()


def _binding(db, account, email, *, required=False):
    bound_email = google_account_binding(db, account)
    if bound_email is not None:
        if bound_email != email:
            raise LocalCommandError("Configured Google address does not match the stored account binding")
        return
    if required:
        raise LocalCommandError("Enroll this Google account before syncing")
    # Existing records or cursors cannot prove which Google account supplied them.
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    for table in ("records", "sync_state"):
        if table in tables and db.execute(f"""
            SELECT 1 FROM {table}
            WHERE (source='gmail' AND account=?)
              OR (source='calendar' AND CASE WHEN json_valid(account)
                    THEN json_extract(account, '$[0]') END=?)
            LIMIT 1
        """, (account, account)).fetchone():
            raise LocalCommandError("Use an unused Google alias when existing data has no account binding")


def _check_binding(path, account, email, *, required=False):
    if path.exists():
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=60)) as db:
            _binding(db, account, email, required=required)
    elif required:
        raise LocalCommandError("Enroll this Google account before syncing")


def _store_binding(path, account, email):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=60)) as db, db:
        db.executescript(Path(__file__).with_name("schema.sql").read_text())
        db.execute("BEGIN IMMEDIATE")
        _binding(db, account, email)
        db.execute("""
            CREATE TABLE IF NOT EXISTS google_account_bindings (account TEXT PRIMARY KEY, email TEXT NOT NULL)
        """)
        db.execute("INSERT OR IGNORE INTO google_account_bindings VALUES (?, ?)", (account, email))


@contextmanager
def _grant_directory():
    try:
        root = os.open("local", _DIRECTORY)
        try:
            info = os.fstat(root)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise OSError
            directory = os.open("google-oauth", _DIRECTORY, dir_fd=root)
            try:
                info = os.fstat(directory)
                if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    raise OSError
                try:
                    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise LocalCommandError("Another manual Google operation is running") from None
                yield directory
            finally:
                os.close(directory)
        finally:
            os.close(root)
    except OSError:
        raise LocalCommandError("Google OAuth local storage is inaccessible or has unsafe permissions") from None


def _private_file(info):
    return (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_uid == os.getuid() and info.st_nlink == 1)


def _read_json(directory, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    except OSError:
        raise LocalCommandError("Cannot safely open the Google OAuth file") from None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not _private_file(info):
            raise LocalCommandError("Google OAuth files must be private regular files (0600)")
        try:
            value = json.loads(file.read(16385)) if info.st_size <= 16384 else None
        except (ValueError, RecursionError):
            value = None
        if not isinstance(value, dict):
            raise LocalCommandError("Invalid Google OAuth file")
        return value


def _save_grant(directory, name, binding, token, *, previous):
    temporary = None
    if previous is None:
        fd = os.open(".", os.O_WRONLY | os.O_TMPFILE, 0o600, dir_fd=directory)
    else:
        temporary = ".grant-" + secrets.token_hex(16)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            os.fchmod(file.fileno(), 0o600)
            json.dump(binding | {"refresh_token": token}, file)
            file.flush()
            os.fsync(file.fileno())
            if temporary is None:
                # An unnamed inode gains its only link at publication, without replacing a destination.
                try:
                    os.link(f"/proc/self/fd/{file.fileno()}", name, dst_dir_fd=directory, follow_symlinks=True)
                except FileExistsError:
                    raise LocalCommandError("The Google grant path is already occupied") from None
            else:
                if _read_json(directory, name) != previous:
                    raise LocalCommandError("The stored Google grant changed during this operation")
                os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
    os.fsync(directory)


def _client(directory):
    document = _read_json(directory, "desktop-client.json")
    installed = document.get("installed") if document else None
    if (not isinstance(installed, dict) or "web" in document
            or not _matches(installed.get("client_id"), _CLIENT_ID)
            or not _matches(installed.get("client_secret"), _BEARER)):
        raise LocalCommandError("Provide a Google Desktop app client in local/google-oauth/desktop-client.json")
    # Rebuild the configuration so files cannot select endpoints or redirects.
    return dict(client_id=installed["client_id"], client_secret=installed["client_secret"],
                auth_uri=_AUTH_URI, token_uri=_TOKEN_URI, redirect_uris=["http://127.0.0.1"])


@contextmanager
def _quiet_oauth():
    # The OAuth SDK logs request bodies and the callback URL at verbose levels.
    previous = logging.root.manager.disable
    logging.disable(max(logging.CRITICAL, previous))
    try:
        yield
    finally:
        logging.disable(previous)


def _restrict_transport(session):
    from requests.adapters import HTTPAdapter

    class TokenAdapter(HTTPAdapter):
        def send(self, request, **kwargs):
            if request.url != _TOKEN_URI or request.method != "POST":
                raise LocalCommandError("Invalid Google token request")
            kwargs["timeout"] = 30
            response = super().send(request, **kwargs)
            if 300 <= response.status_code < 400:
                response.close()
                raise LocalCommandError("Google token endpoint redirected the request")
            return response

    session.trust_env = False
    session.mount("https://", TokenAdapter())
    session.adapters.pop("http://").close()


def _check_credentials(credentials):
    granted = credentials.granted_scopes
    if isinstance(granted, str):
        granted = granted.split()
    if (not credentials.valid or credentials.expiry is None
            or not _matches(credentials.token, _BEARER)
            or not _matches(credentials.refresh_token, _BEARER)
            or (granted is not None and set(granted) != set(_SCOPES))):
        raise LocalCommandError("Google OAuth did not return a usable grant for the required scopes")


def _enroll(client, email):
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        raise LocalCommandError("Install the optional Google OAuth extra to enroll") from None
    try:
        with _quiet_oauth():
            flow = InstalledAppFlow.from_client_config(
                {"installed": client}, scopes=_SCOPES, autogenerate_code_verifier=True,
            )
            with flow.oauth2session as session:
                _restrict_transport(session)
                # InstalledAppFlow owns PKCE, state generation and callback validation.
                credentials = flow.run_local_server(
                    host="127.0.0.1", port=0, timeout_seconds=180,
                    authorization_prompt_message=None,
                    success_message="Return to the terminal to check enrollment.",
                    prompt="consent", access_type="offline", login_hint=email,
                )
    except Exception:
        pass
    else:
        return credentials
    raise LocalCommandError("Google OAuth enrollment failed or was declined")


def _grant(directory, account, email):
    client = _client(directory)
    name = f"grant-{account}.json"
    binding = dict(account=account, email=email, client_id=client["client_id"])
    previous = _read_json(directory, name)
    if previous is not None and (
        set(previous) != set(binding) | {"refresh_token"}
        or any(previous[key] != value for key, value in binding.items())
        or not _matches(previous["refresh_token"], _BEARER)
    ):
        raise LocalCommandError("Stored Google grant does not match this account and desktop client")
    return client, name, binding, previous


def enroll_google(config, account, *, renew=False):
    email = _expected_email(config, account)
    database = Path(config["storage"]["database"])
    with _grant_directory() as directory:
        client, name, binding, previous = _grant(directory, account, email)
        _check_binding(database, account, email)
        if (previous is not None) != renew:
            raise LocalCommandError("Use Google enrollment once and --renew for an existing matching grant")
        credentials = _enroll(client, email)
        _check_credentials(credentials)
        GoogleReadOnlyReader(account_alias=account, expected_email=email,
                             access_token=credentials.token).verify_account()
        _store_binding(database, account, email)
        _save_grant(directory, name, binding, credentials.refresh_token, previous=previous)
    return {"status": "enrolled"}


def _token_provider(directory, account, email):
    client, name, binding, previous = _grant(directory, account, email)
    if previous is None:
        raise LocalCommandError("Enroll this Google account before syncing")
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from requests import Session
    except ImportError:
        raise LocalCommandError("Install the optional Google OAuth extra to sync") from None
    credentials = Credentials(
        token=None, refresh_token=previous["refresh_token"], token_uri=_TOKEN_URI,
        client_id=client["client_id"], client_secret=client["client_secret"], scopes=_SCOPES,
    )

    def access_token():
        nonlocal previous
        if _read_json(directory, name) != previous:
            raise LocalCommandError("The stored Google grant changed during this operation")
        if not credentials.valid:
            try:
                with _quiet_oauth(), Session() as session:
                    _restrict_transport(session)
                    credentials.refresh(Request(session=session))
            except Exception:
                raise LocalCommandError("Google OAuth refresh failed. Check the grant before retrying.") from None
            _check_credentials(credentials)
            if credentials.refresh_token != previous["refresh_token"]:
                GoogleReadOnlyReader(account_alias=account, expected_email=email,
                                     access_token=credentials.token).verify_account()
                _save_grant(directory, name, binding, credentials.refresh_token, previous=previous)
                previous = binding | {"refresh_token": credentials.refresh_token}
        return credentials.token

    return access_token


def sync_google(config, source, account, calendar=None):
    email = _expected_email(config, account)
    if source == "gmail":
        accounts = config.get("gmail", {}).get("accounts", {})
        if not isinstance(accounts, dict) or accounts.get(account) != "personal":
            raise LocalCommandError("Gmail sync requires explicit personal account permission")
    elif source == "calendar":
        if not _matches(calendar, _CALENDAR_ID) or calendar.lower() == "primary":
            raise LocalCommandError("Calendar sync requires a concrete Calendar ID")
        if encode([account, calendar]) not in allowed_targets(config):
            raise LocalCommandError("Calendar sync requires explicit account and calendar permission")
    else:
        raise LocalCommandError("Invalid Google sync source")
    with _grant_directory() as directory:
        _check_binding(Path(config["storage"]["database"]), account, email, required=True)
        reader = GoogleReadOnlyReader(account_alias=account, expected_email=email,
                                      access_token=_token_provider(directory, account, email))
        if source == "gmail":
            return sync_gmail(config, account, reader)
        return sync_calendar(config, account, calendar, reader.list_events, apply_config=False)
