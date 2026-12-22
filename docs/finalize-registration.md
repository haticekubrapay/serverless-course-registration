# FinalizeRegistration

Use the Python 3.12 handler `src.handlers.finalize_registration.lambda_handler`.
It records the final business outcome for one registration. All course decisions
come from DynamoDB. The handler ignores any caller-supplied item list, status or
timestamp.

## Input

Both paths require the registration ID from [LoadRegistration](load-registration.md)
and the calling Step Functions execution ID from `$$.Execution.Id`.

### Normal completion

After [ProcessEnrollment](process-enrollment.md), pass both IDs and omit
`rejectionReason` or set it to `null`.

```json
{
  "registrationId": "REQ-T6b",
  "executionId": "exec-REQ-T6b"
}
```

Every stored item must already be `APPROVED` or `REJECTED`. If any item
is still `PENDING`, the handler raises `UnresolvedItemsError` without writing.

### Student-level rejection

When a [student check](student-checks.md) returns `valid: false`, pass its
`rejectionReason` alongside both IDs. The accepted codes are
`STUDENT_NOT_FOUND`, `STUDENT_NOT_ACTIVE` and `OUTSTANDING_TUITION`.

```json
{
  "registrationId": "REQ-T3",
  "executionId": "exec-REQ-T3",
  "rejectionReason": "OUTSTANDING_TUITION"
}
```

The handler rejects every remaining `PENDING` item with that reason. Previously
approved courses and earlier rejection reasons stay intact. If there are no
pending items, the existing decisions alone determine the result. A technical
failure in a student check must propagate as an error.

## Output

Both paths return the registration identifiers, final status, UTC processing
timestamp and all item outcomes ordered by original `itemIndex`. For example,
the normal [T6b scenario](test-scenarios.md) returns a mixed result.

```json
{
  "registrationId": "REQ-T6b",
  "studentId": "S16",
  "semester": "2026-FALL",
  "status": "PARTIALLY_APPROVED",
  "processedAt": "2026-08-15T10:00:00Z",
  "items": [
    {
      "itemIndex": 0,
      "courseId": "ENG101",
      "sectionId": "T6b",
      "status": "APPROVED",
      "rejectionReason": null
    },
    {
      "itemIndex": 1,
      "courseId": "CS201",
      "sectionId": "T6b",
      "status": "REJECTED",
      "rejectionReason": "PREREQUISITE_NOT_MET"
    }
  ]
}
```

| Item outcomes after the transaction | Final request status |
| --- | --- |
| All approved | `APPROVED` |
| At least one approval and one rejection | `PARTIALLY_APPROVED` |
| All rejected | `REJECTED` |

## Atomicity and retries

The handler strongly reads the request and queries every page of
`RegistrationItems`. LoadRegistration creates a fixed set of 1–98 items
with consecutive zero-based indexes. Subsequent steps must preserve those
keys. FinalizeRegistration checks the indexes and derives the outcome
using the stored decisions and any pending rejections in this transaction.

One DynamoDB `TransactWriteItems` call contains at most 99 operations.

- Update `RegistrationRequests.status` and `processedAt` only while the request
  is `PROCESSING` and `processingExecutionId` matches the caller.
- Check each decided item's observed status, course ID and section ID.
- On the student-rejection path, update each remaining item only if it
  still matches the course and section and remains `PENDING`.

A condition failure rolls back the entire operation. If a concurrent
enrollment wins, the handler reads the new decisions and recomputes the
outcome. A same-owner retry after completion returns the stored result and
the original `processedAt` without writing, even if the retry supplies a
different allowed reason. Enrollments, counters and notification state
are untouched. This handler sends no messages.

## Errors

| Error | Meaning |
| --- | --- |
| `ValueError` | Invalid identifiers or unsupported student rejection reason. |
| `OwnershipError` | Different or missing execution owner, or a request state such as `FAILED` that cannot be finalized. |
| `UnresolvedItemsError` | A normal completion or completed replay encountered pending work. |
| `RuntimeError` | Missing or inconsistent stored request or item data. |
| `TransactionConflict` or transport error | Conditional conflict, read timeout or connection closure persisted through three attempts. |
| Other AWS SDK errors | Technical failure propagated to the caller. |

The handler retries conflicts, read timeouts and connection closures with
jitter and fresh reads. Technical errors never become business rejections.
