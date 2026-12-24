"""Read-only Google REST callbacks for one verified account."""

import http.client
import json
import re
from contextlib import closing
from typing import Callable
from urllib.parse import quote, urlencode

from .calendar import CalendarSyncTokenExpired
from .errors import LocalCommandError
from .gmail_sync import GmailNotFound, _history_id

_GMAIL_HOST = "gmail.googleapis.com"
_MAILBOX = "/gmail/v1/users/me"
_CALENDAR_HOST = "www.googleapis.com"
_DOMAIN_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_DOMAIN = _DOMAIN_LABEL + rf"(?:\.{_DOMAIN_LABEL})+"
_EMAIL = re.compile(r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*@" + _DOMAIN)
_CALENDAR_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+#-]*(?:@" + _DOMAIN + r")?")
_MESSAGE_ID = re.compile(r"[A-Za-z0-9_-]+")
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")


def _matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _cursor(query, key, value):
    if value is None:
        return
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]+", value):
        raise LocalCommandError("Invalid Google pagination or sync token")
    query[key] = value


class GoogleReadOnlyReader:
    """Implement GmailReader and expose list_events for sync_calendar."""

    __slots__ = ("_alias", "_email", "_access_token", "_token_provider", "_verified")

    def __init__(self, *, account_alias: str, expected_email: str, access_token: str | Callable[[], str]):
        if (not isinstance(account_alias, str) or not account_alias or not account_alias.isprintable()
                or account_alias != account_alias.strip()):
            raise LocalCommandError("Invalid Google account alias")
        if not _matches(expected_email, _EMAIL):
            raise LocalCommandError("Invalid expected Google account address")
        if not callable(access_token) and not _matches(access_token, _BEARER):
            raise LocalCommandError("Invalid Google OAuth access token")
        self._alias = account_alias
        self._email = expected_email.lower()
        self._token_provider = access_token if callable(access_token) else None
        self._access_token = None if self._token_provider is not None else access_token
        self._verified = False

    def _get(self, host, path, query=None, *, status_error=None):
        target = f"{path}?{urlencode(query)}" if query else path
        try:
            with closing(http.client.HTTPSConnection(host, timeout=30)) as connection:
                connection.set_debuglevel(0)
                connection.request("GET", target, headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {self._access_token}",
                })
                with connection.getresponse() as response:
                    status = response.status
                    payload = json.loads(response.read().decode("utf-8")) if status == 200 else None
        except Exception:
            # Transport and decoder errors can retain request or response data.
            pass
        else:
            if status == 200 and isinstance(payload, dict) and "error" not in payload:
                return payload
            if status == 200:
                raise LocalCommandError("Invalid Google REST response")
            if status_error is not None and status == status_error[0]:
                raise status_error[1]()
            raise LocalCommandError(f"Google REST request failed (HTTP {status})")
        raise LocalCommandError("Google REST request or response decoding failed")

    def _require_alias(self, account):
        if account != self._alias:
            raise LocalCommandError("Google reader account alias does not match")

    def _profile(self):
        self._verified = False
        profile = self._get(_GMAIL_HOST, f"{_MAILBOX}/profile")
        email = profile.get("emailAddress")
        if not _matches(email, _EMAIL) or email.lower() != self._email:
            raise LocalCommandError("Google OAuth account does not match the expected address")
        self._verified = True
        return profile

    def _verify(self, account):
        self._require_alias(account)
        if self._token_provider is not None:
            token = self._token_provider()
            if not _matches(token, _BEARER):
                raise LocalCommandError("Invalid Google OAuth access token")
            if token != self._access_token:
                self._access_token = token
                self._verified = False
        if not self._verified:
            return self._profile()

    def verify_account(self):
        self._verify(self._alias)

    def require_account_binding(self, account, email):
        self._require_alias(account)
        if email != self._email:
            raise LocalCommandError("Google reader address does not match the stored account binding")

    def mailbox_history_id(self, account: str) -> str:
        profile = self._verify(account)
        if profile is None:
            profile = self._profile()
        return _history_id(profile.get("historyId"))

    def list_messages(self, account: str, *, includeSpamTrash=True, pageToken=None) -> dict:
        if includeSpamTrash is not True:
            raise LocalCommandError("Gmail sync requires spam and trash in the message listing")
        query = {"includeSpamTrash": "true"}
        _cursor(query, "pageToken", pageToken)
        self._verify(account)
        return self._get(_GMAIL_HOST, f"{_MAILBOX}/messages", query)

    def get_message(self, account: str, message_id: str, *, format: str) -> dict:
        if not _matches(message_id, _MESSAGE_ID):
            raise LocalCommandError("Invalid Gmail message ID")
        if format != "raw":
            raise LocalCommandError("Gmail sync requires raw messages")
        self._verify(account)
        return self._get(_GMAIL_HOST, f"{_MAILBOX}/messages/{message_id}", {"format": "raw"},
                         status_error=(404, GmailNotFound))

    def list_history(self, account: str, *, startHistoryId, pageToken=None) -> dict:
        query = {"startHistoryId": _history_id(startHistoryId)}
        _cursor(query, "pageToken", pageToken)
        self._verify(account)
        return self._get(_GMAIL_HOST, f"{_MAILBOX}/history", query,
                         status_error=(404, GmailNotFound))

    def list_events(self, account: str, *, calendarId, showDeleted=True, singleEvents=False,
                    syncToken=None, pageToken=None) -> dict:
        if not _matches(calendarId, _CALENDAR_ID) or calendarId.lower() == "primary":
            raise LocalCommandError("Invalid concrete Google Calendar ID")
        if showDeleted is not True or singleEvents is not False:
            raise LocalCommandError("Calendar sync requires deletions and unexpanded recurrences")
        query = {"showDeleted": "true", "singleEvents": "false"}
        _cursor(query, "syncToken", syncToken)
        _cursor(query, "pageToken", pageToken)
        self._verify(account)
        calendar_segment = quote(calendarId, safe="")
        path = f"/calendar/v3/calendars/{calendar_segment}/events"
        expired = (410, CalendarSyncTokenExpired) if syncToken is not None else None
        return self._get(_CALENDAR_HOST, path, query, status_error=expired)
