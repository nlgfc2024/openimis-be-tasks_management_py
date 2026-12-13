# UAT-042 task record links

Deploy this backend before the UAT-042 task frontend. Apply the schema migration
and backfill existing task relationships before enabling beneficiary Tasks tabs:

```sh
python manage.py migrate tasks_management
python manage.py backfill_task_record_links --batch-size 200
```

The command is idempotent and resumable. `--task-id <raw task UUID>` restricts it
to one task. It writes only the new relationship index. Existing task sources,
business events, assignment and resolution rules are preserved. Backfill uses
persisted entities and upload rows; it does not rerun enrolment eligibility.
Unresolvable historical proposals retain their approval preview without an
invented live-record link.

New tasks snapshot affected record identifiers at creation. Submitted upload row
identifiers are retained even when final people or households have not been
created yet. Their persisted results can subsequently resolve to the proper
programme enrolment. Existing invalid upload rows are excluded. Payroll and
household membership snapshots do not follow later additions or worker transfers.
Household lookup uses the shared authoritative verified-primary-worker selector,
not the editable membership recipient flag.
Successful generic create approvals append their resulting record without
replacing the original approval entity.

Snapshot failures are logged inside a separate savepoint so they do not roll
back the submitted task or approval. The backfill can retry tasks without links.
Legacy extraction failures similarly return an empty related-record page while
leaving the approval and its preview available.

The optional-module adapters load models lazily and apply both the owning
module's read permissions and its row/programme scope. A visible shared task
does not grant record access. Deleted/uninstalled targets are omitted. Labels
are resolved for the current reader and are never stored in the index.

## API

```graphql
query TaskContext($task: ID!, $offset: Int!, $limit: Int!) {
  task(id: $task, first: 1) {
    edges {
      node {
        relatedRecords(offset: $offset, limit: $limit) {
          records {
            kind
            id
            navigationId
            label
            benefitPlanId
            benefitPlanNavigationId
          }
          hasNextPage
        }
      }
    }
  }
}
```

`id` / `benefitPlanId` are raw UUIDs. `navigationId` /
`benefitPlanNavigationId` are Relay IDs for the registered GraphQL types, matching
the existing frontend record pages. Navigation IDs are null if the target's
GraphQL type is not registered. The API returns no URLs.

Pagination is over authorized, deduplicated records. The default page size is
20, capped at 50. A list can request `limit: 1`; task details request subsequent
pages. No inaccessible counts are returned. Batch reads group identifiers by
model rather than fetching each beneficiary separately.

Reverse lookup accepts both `relatedRecordKind` and `relatedRecordId` on the
existing `task` connection. The ID must be a raw UUID and the kind a supported
semantic type: `INDIVIDUAL`, `HOUSEHOLD`, `BENEFICIARY`, `GROUP_BENEFICIARY`,
`BENEFIT_PLAN`, `PAYROLL` or `PAYMENT_CYCLE`. Partial/invalid filters fail rather
than returning an unfiltered task list. Existing task visibility remains in
force. Enrolment lookup includes matching submitted person/household references
only for that enrolment's programme, including persisted upload results.

The `sources` list filter supports embedded tabs with multiple source codes.
An explicitly empty `entityIds` list now returns no tasks.

Legacy tasks can display computed navigation before backfill, without writes on
reads. Complete reverse lookup requires the backfill above. Legacy non-JSON
payload strings are not evaluated; above-limit approvals retain their payroll
context when a proposed beneficiary cannot be reliably identified.

## Tests

```sh
python manage.py test tasks_management
```

The new integration cases cover programme isolation, actual GraphQL contracts,
ID formats, duplicate candidates, person/household enrolments, uploaded records
created after submission, invalid upload rows, stable payroll/household
membership, record permissions, deletion/uninstalled modules, safe legacy
fallbacks, pagination and repeatable backfills.
