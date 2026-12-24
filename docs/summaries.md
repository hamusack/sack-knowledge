# Local summaries and overviews

Use `sack_knowledge.summaries.generate_summary` from trusted local Python
code. Pass an existing SQLite database and a callable that runs locally.
The callable receives record text in process, so use an offline implementation
you control. This API provides no model, network client, job, or callback sandbox.

```python
from sack_knowledge.query import Query
from sack_knowledge.summaries import generate_summary, record_correction


def fixture_generator(request):
    return {
        "target_id": request["target_id"],
        "body": "Synthetic fixture summary.",
        "evidence_ids": [request["records"][0]["id"]],
    }


database = fixture_config["storage"]["database"]
record_correction(
    database,
    corrected_at="2025-01-01",
    target="summary",
    rule="Use dates from the selected records.",
)
result = generate_summary(
    database,
    target_kind="day",
    target_id=20250101,
    record_ids=[1, 2],
    model="fixture-local",
    generator=fixture_generator,
)
if result["state"] == "valid":
    item = Query(fixture_config).get([result["id"]])
```

Supply 1 to 100 distinct positive SQLite record IDs. The combined title and
body limit is 120,000 characters. The selection must consist entirely of
locally visible, undeleted records belonging to the target. Dates use UTC.

| Target kind | Integer target ID and membership |
| --- | --- |
| `thread` | Include the anchor record ID. Gmail records share its account and Gmail thread. Discord records share its guild and channel and follow reply links to the anchor through the selected records. |
| `meeting` | The event ID already assigned to each selected record. |
| `day` | The UTC date as `YYYYMMDD`. Each selected record has that creation date. |
| `person` | The person ID linked to each selected record. |
| `project` | The project ID already assigned to each selected record. |

The generator receives `target_kind`, `target_id`, `model`, `body_limit`,
`records`, and `corrections`. Each record has `id`, `source`, `created_at`,
`original_ref`, `title`, and `body`. Each correction has `corrected_at` and
`rule`. An operator records human-authored rules using an ISO date and one
line of up to 500 characters. Use `summary` for thread, meeting, and day
rules and `overview` for person and project rules. Matching rules are supplied
in date and insertion order each time generation runs.

The callable returns a dictionary with exactly the three keys shown in the
example. The target ID must match. The body must have nonblank text within
1,200 characters for summaries or 600 for overviews. Evidence must be a
nonempty list of distinct integer IDs drawn from the supplied records.
Validation checks scope and format. Factual accuracy requires human review.
An exception or invalid response gets one retry. A second failure stores a
`pending` entry with an empty body and no citations.

After recording a correction, an operator can call
`release_pending_summary(database, target_kind="day", target_id=20250101)`
from `sack_knowledge.summaries`. It returns `True` when the matching pending
entry becomes eligible for regeneration and `False` when there is no matching
pending entry. Then call `generate_summary` again with the same record IDs.
Releasing a target updates its state only. Other pending and valid targets
keep their existing state.

The same available selection reuses its `valid` or `pending` entry. A model-label
or correction change takes effect the next time generation is otherwise
needed. Record edits, deletion, local access withdrawal, or relevant
assignment changes invalidate dependent results, including results that
never cited the affected input. Pass a new selection to regenerate when
records are added or removed from the scope. The API uses the explicit list,
so a newly imported record affects the scope when the caller includes it.
An invalid or oversized proposed selection returns
`{"state": "invalid", "id": None}` and preserves any existing summary whose
inputs are still current. An overlapping database commit can also return this
result, even for an unrelated commit. Run again with current inputs. When generations overlap, the
first saved result wins. Invalidated text can remain in the local SQLite
file until regeneration.

Local `Query.search(target="summary")` returns valid summaries as `s:<id>`.
Search filters match a supplied record and the newest matching record
provides the result's date and source reference. Local `Query.get` returns
the body, target, model label, UTC generation time, and evidence as
`r:<id>` references, subject to the query response cap. Those references
can be fetched for original-record provenance. External profiles expose
legacy record summaries under the existing permissions and omit these
generated summaries.
