# Manual Gmail and Google Calendar reads

Create a `GoogleReadOnlyReader` for one account and one short-lived OAuth
access token supplied by the caller in memory. The alias must match the
local allow-list, and `expected_email` must be the canonical address
returned by Gmail. The reader compares ASCII email addresses
case-insensitively. Keep each local alias tied to the same Google account
across runs because the database uses the alias for its stored state.

Gmail requires `https://www.googleapis.com/auth/gmail.readonly`. Add
`https://www.googleapis.com/auth/calendar.events.readonly` for Calendar.
The reader verifies the token account through Gmail `users.getProfile`
before listing or fetching messages, history, or events. This uses the
Gmail scope already present in the combined flow. Calendar via this reader
also needs a Gmail-enabled account and the Gmail scope. Verification binds
the token to the expected account. Existing local permissions select the
mailbox and Calendars to sync, and Google controls calendar access.
[Gmail profile reference](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users/getProfile)
· [Calendar events.list reference](https://developers.google.com/workspace/calendar/api/v3/reference/events/list)

```python
from sack_knowledge.calendar import sync_calendar
from sack_knowledge.gmail_sync import apply_gmail_permissions, sync_gmail
from sack_knowledge.google_readers import GoogleReadOnlyReader


def sync_personal_google(config, alias, expected_email, calendar_id, access_token, archive_root):
    # The supplied config contains the complete Gmail and Calendar allow-lists.
    reader = GoogleReadOnlyReader(
        account_alias=alias, expected_email=expected_email, access_token=access_token
    )
    apply_gmail_permissions(config)
    gmail = sync_gmail(config, alias, reader, root=archive_root)
    calendar = sync_calendar(config, alias, calendar_id, reader.list_events)
    return gmail, calendar
```

Use this only for approved personal data. Gmail sync reads the whole
allowed mailbox, including spam and trash. Pass a concrete Calendar ID
from the allow-list. The reader accepts ordinary ASCII Google IDs such
as email-shaped and group calendar IDs. The dynamic `primary` alias is
rejected. Calendar sync includes cancellations and stores recurring
series without expanding instances. The two syncs commit independently.
[Gmail permission and storage details](gmail-sync.md)

Gmail history HTTP 404 triggers the core sync's full-scan fallback.
A Gmail message HTTP 404 marks that message as gone. Calendar HTTP 410
triggers a full rescan when the request included a sync token. Other
HTTP failures abort the affected sync with a redacted diagnostic.
[Gmail history.list reference](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.history/list)
· [Calendar incremental sync guide](https://developers.google.com/workspace/calendar/api/guides/sync)

The reader uses verified HTTPS connections directly to Google's API hosts,
with a 30-second socket timeout and one response in memory at a time.
Redirects are rejected. The caller supplies and replaces expired tokens
and decides when to retry failures, including rate limits. Create a fresh
reader for each manual run or new token. The reader provides no enrollment,
refresh, token persistence, calendar discovery, CLI command, or scheduling.
Keep access tokens out of configuration, logs, tracing, and command-line
arguments. The checked-in tests use synthetic responses without Google
API calls.
