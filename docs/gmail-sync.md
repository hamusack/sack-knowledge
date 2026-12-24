# Local Gmail sync

Use the Python sync callable with the existing project configuration.
The callable performs no network or credential operations of its own.
See [Google REST readers](google-readers.md) for the HTTPS adapter or use
a fixture reader for offline runs.

```python
from sack_knowledge.config import load_config
from sack_knowledge.gmail_sync import apply_gmail_permissions, sync_gmail
from sack_knowledge.query import Query

config = load_config("local/config.toml")
config["gmail"] = {"accounts": {"sample": "personal"}}
apply_gmail_permissions(config)
sync_gmail(config, "sample", fixture_reader)
matches = Query(config).search("order number", source="gmail", target="body")
config["gmail"]["accounts"] = {}
apply_gmail_permissions(config)  # Revoke all access offline.
```

The allow-list replaces the previous list. Opt in only a whole personal
mailbox. Mixed, work, and shared mailboxes are outside this interface. Use a
stable alias for each fixture mailbox. The adapter is responsible for routing
every operation to the requested alias and supplying account-scoped results.
Consent is a caller declaration. The code cannot classify mailbox contents.

Implement these methods on `fixture_reader`:

| Method | Fixture response |
| --- | --- |
| `mailbox_history_id(account)` | Current mailbox history ID as a decimal string, including for an empty mailbox |
| `list_messages(account, **params)` | Gmail messages.list response, honoring `includeSpamTrash=True` and any `pageToken` |
| `get_message(account, message_id, *, format)` | Gmail messages.get response with `format="raw"` and base64url RFC message bytes |
| `list_history(account, **params)` | Gmail history.list response, honoring `startHistoryId` and any `pageToken` |

Raise `GmailNotFound` for HTTP 404 from history.list or messages.get.
A history 404 during incremental sync
triggers a full scan. A message 404 means the message has disappeared.
Full sync reads the mailbox history ID before listing messages. When the
listing has multiple pages, it checks the history ID again after the last
page. A changed ID aborts the run before any RAW fetch, preserving the
previous checkpoint and searchable records. Retry later if the mailbox
changes during enumeration. History cannot recover an unchanged ID skipped
when a deletion shifts a page boundary.

After accepting the listing, sync fetches RAW messages and replays history
from the starting ID to pick up concurrent changes. A known message missing
from the enumeration is checked by ID before its record can be marked deleted.
If history expires during a full sync, the previous checkpoint and searchable
records are preserved. Label-only changes need no update
because all labels, spam, and trash are in scope and labels are never indexed.
The terminal history page determines the checkpoint. Later changes can be
picked up on the next sync.

The existing database contains Gmail records, chunks, permissions,
checkpoints, and the local-only `gmail_fts` index. Search from the local CLI
with `python -m sack_knowledge search --source gmail --target body "order number"`.
Gmail participates in local search, get, and count. It is excluded from
external profiles, the shared lexical and evaluation indexes, and embeddings.
The extractor removes common marked quotes and signatures from searchable text.
MIME extraction is best-effort and holds one message in memory. SQLite stages
the mailbox on disk.

Originals go under `local/gmail/YYYY-MM/<account-hash>/` using the Gmail UTC
internal date and a filename derived from the message ID and original bytes.
Original bytes include attachments. A deletion hides the record from search
and retains its original. Permission removal hides that account's results
immediately after commit and leaves its files and checkpoint on disk.
An in-flight adapter call can finish, but its response cannot be archived
after permission removal commits. Re-enabling makes the retained index
available again. Use a trusted private
directory on a local Linux filesystem with hard links, directory fsync,
and SQLite FTS5. Completed original files can remain after a failed run.
The previous records, index, and checkpoint remain usable, and retries reuse
matching originals. The existing backup includes the SQLite online snapshot
and completed originals under its private root. It skips temporary Gmail
writes. If you override the sync root, keep it inside the configured backup
scope or back it up separately.

See Google's [Gmail sync guide](https://developers.google.com/workspace/gmail/api/guides/sync)
and [history.list reference](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.history/list).
