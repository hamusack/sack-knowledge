# Manual Gmail and Google Calendar sync

Use these commands for approved personal data. Enrollment verifies your
Google account and stores its refresh grant locally. Each sync command
fetches one mailbox or one calendar. The scheduled `refresh` command
continues to run independently of Google enrollment.

## Set up desktop OAuth

1. Enable the Gmail and Google Calendar APIs for your Google Cloud
   project, configure its consent screen and create a **Desktop app**
   OAuth client. Use the appropriate test-user settings for your account.
   [Google's Desktop app OAuth guide](https://developers.google.com/identity/protocols/oauth2/native-app)
2. From the repository root, install the optional extra with
   `.venv/bin/python -m pip install -e '.[google]'`. Create a private
   directory with `mkdir -p -m 700 local/google-oauth`. Use
   `chmod go-w local` to prevent other users from replacing that directory.
   Save the desktop client JSON from Google as
   `local/google-oauth/desktop-client.json`
   and set its mode to `0600`. The directory must be owned by the CLI
   user and have mode `0700`. Use a Linux filesystem that supports
   `O_TMPFILE` for atomic first enrollment, such as ext4 or XFS.
   These files are outside the scheduled
   backup set. Recreate the client file and enroll on a restored system.
   The database backup retains each alias's verified address binding.
3. Add the expected canonical Gmail address and the intended sources to
   `local/config.toml`. Use a stable alias of up to 64 lowercase ASCII
   letters, digits, underscores or hyphens, beginning with a letter or
   digit. Use a separate alias for another Google account or for a new
   enrollment where an old alias already has synced data without a verified
   address binding.

   ```toml
   [google.accounts]
   personal = "person@example.com"

   [gmail.accounts]
   personal = "personal"

   [calendar.accounts]
   personal = ["approved-calendar@example.com"]
   ```

## Enroll and sync

Run enrollment on the desktop with the system browser. It uses a
loopback callback and requests Gmail read-only and Calendar events
read-only access. Gmail must be enabled even for Calendar-only sync
because the Gmail profile verifies the address. Complete consent in the
browser and check the terminal result.

```sh
.venv/bin/python -m sack_knowledge google-enroll personal
.venv/bin/python -m sack_knowledge gmail-permissions
.venv/bin/python -m sack_knowledge calendar-permissions
.venv/bin/python -m sack_knowledge sync gmail --account personal
.venv/bin/python -m sack_knowledge sync calendar --account personal --calendar approved-calendar@example.com
```

The permission commands apply their source's complete allow-list
offline. Apply each list after editing it. A sync requires the target in
both the current configuration and the applied allow-list. Gmail sync
includes spam and trash. Calendar sync uses the specified concrete ID,
includes cancellations, and leaves recurring series unexpanded.

Access tokens are held in memory and refreshed as needed during sync.
Keep the refresh grant file private and let the CLI manage it. To replace
an expired or revoked grant after expressly deciding to reconnect, run
`google-enroll personal --renew` with the same address and desktop
client. The command checks the newly authorized account before replacing
the grant. Sync aborts on authorization failure and can be run again
after the grant is restored. To stop ingestion and hide stored records,
remove the target from its allow-list and apply that list offline. To
withdraw Google authorization, remove the app's access in your Google
Account. Keep the alias binding for subsequent runs.

## In-memory reader for Python callers

Create a `GoogleReadOnlyReader` for one account and one short-lived OAuth
access token supplied by the caller in memory. The alias must match the
local allow-list, and `expected_email` must be the canonical address
returned by Gmail. The reader compares ASCII email addresses
case-insensitively. Keep each local alias tied to the same Google account
across runs because the database uses the alias for its stored state.
When an alias has an enrollment binding in the database, construct a
`GoogleReadOnlyReader` with that address and pass the reader directly to
Gmail or its bound `reader.list_events` method to Calendar. Apply the
allow-lists separately before syncing a bound alias. Both syncs check the
saved binding before fetching and recheck it before publishing.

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

Run the offline permission commands above after allow-list edits and
before running the sync function.

```python
from sack_knowledge.calendar import sync_calendar
from sack_knowledge.gmail_sync import sync_gmail
from sack_knowledge.google_readers import GoogleReadOnlyReader


def sync_personal_google(config, alias, expected_email, calendar_id, access_token, archive_root):
    # The supplied config contains the complete Gmail and Calendar allow-lists.
    reader = GoogleReadOnlyReader(
        account_alias=alias, expected_email=expected_email, access_token=access_token
    )
    gmail = sync_gmail(config, alias, reader, root=archive_root)
    calendar = sync_calendar(config, alias, calendar_id, reader.list_events, apply_config=False)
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
and decides when to retry failures, including rate limits, when using the
reader directly. Create a fresh reader for each manual run or new token.
Keep access tokens out of configuration, logs, tracing, and command-line
arguments. The checked-in tests use synthetic responses without Google
API calls.
