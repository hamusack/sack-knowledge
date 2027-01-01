# Recording intake contract

Send the listed files into `intake/<session_id>/` first, then publish
`manifest.json` by atomic rename. Use rsync's default temporary-file transfer
behavior and exclude in-place writes. Once the manifest is visible, keep the
session unchanged. To repair a rejected session, withdraw the manifest before
replacing files and publish it again last. An interrupted repair can be retried.

## manifest.json

See [manifest.example.json](manifest.example.json). The example digest and size
describe the synthetic bytes `abc`.

| Field | Type | Required |
| --- | --- | --- |
| `schema` | String, `meeting-recording/v1` | Yes |
| `session_id` | Lowercase UUIDv7 string matching the directory name | Yes |
| `device_id` | String | Yes |
| `recorder` | Object with strings `name`, `version`, `os` | Yes |
| `started_at`, `ended_at` | ISO 8601 datetime strings with offsets, in chronological order | Yes |
| `ended_reason` | String, one of `mic_released`, `manual_stop`, `silence`, `max_duration`, `crash_recovered` | Yes |
| `trigger` | Object with string `mode`, string `service`, and array of strings `signals`. Optional string `app_bundle_id` | Yes |
| `calendar` | Object with boolean `matched`, optional string `title` and optional nonnegative integer `attendee_count` | No |
| `consent` | Object with boolean `announced` and optional string `method` | No |
| `audio_route` | Object with strings `output` and `input` for device types and boolean `bluetooth` | No |
| `tracks` | Nonempty array of track objects | Yes |
| `policy` | Object with string `external_ai` and optional `audio_retention_days` (nonnegative integer or null) | No |

`trigger.service` is `google_meet`, `teams`, `discord`, or `unknown`.
Additional object keys are allowed. Each track requires the fields below.

| Field | Type |
| --- | --- |
| `role` | String, `mic`, `system`, or `mixed` |
| `codec` | String |
| `sample_rate`, `channels` | Positive integers |
| `files` | Nonempty array of file objects |

Each file object requires the fields below.

| Field | Type |
| --- | --- |
| `name` | String matching `[A-Za-z0-9][A-Za-z0-9_.-]{0,199}`, without `..`. Names must be unique across tracks. `manifest.json` and `state.json` are reserved |
| `start_offset_ms`, `duration_ms`, `bytes` | Nonnegative integers |
| `sha256` | String of 64 hexadecimal digits |

The session is flat and contains only the manifest and listed regular files.
Links and subdirectories are rejected.

## ack.json

See [ack.example.json](ack.example.json). All fields are required.

| Field | Type |
| --- | --- |
| `schema` | String, `meeting-recording-ack/v1` |
| `session_id` | Lowercase UUIDv7 string |
| `status` | String, `committed` |
| `received_at` | UTC datetime string for the completed intake stage |
| `files` | Positive integer count of committed files, excluding the manifest |
| `sha256_ok` | Boolean, `true` |

## Layout and retry behavior

- `store/<session_id>/` holds the original session and `state.json`. Intake and
  store share a filesystem so the server can rename the directory atomically.
- `receipts/<session_id>.ack.json` holds the receipt. An identical validated
  retry republishes the original receipt and leaves the retry in intake.
  The sender can remove the retry directory after reading the receipt.
  Deduplication compares the complete mapping of names to sizes and hashes.
  A sender must use each ID for a single immutable recording. A receipt refers
  to the first committed payload for that ID.
- Failed checks and conflicts stay in intake. The server logs reasons to
  stderr on each scan and does not publish a receipt for the rejected payload.
- `receipts/status.json` contains integer `free_bytes`, `level` (string
  `ok`, `warn`, or `stop`), and UTC `checked_at`. At `stop`, the server
  leaves new sessions in intake and can still acknowledge verified retries.
- `tombstones/<session_id>.json` contains only `session_id` and UTC
  `deleted_at`. Deletion removes the stored session, state, and receipt.
- `state.json` contains `session_id`, `last_completed_stage`, and
  `completed_at` (stage names mapped to UTC datetimes). The first stage is
  `committed`. Future stages can retry after partial failure and must be
  safe to rerun with the same session. Each stage must publish its output
  durably before returning. The completed prefix of the stage list is fixed
  for an existing session.
