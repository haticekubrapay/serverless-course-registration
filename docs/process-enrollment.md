# ProcessEnrollment

The Python 3.12 handler `src.handlers.process_enrollment.lambda_handler`
makes one pass over a registration after the [student checks](student-checks.md)
pass and the [ValidateCourse](validate-course.md) Map returns. Invoke it once
for the registration. Each pending selection gets its own transaction.

## Input

Supply the request identifiers from [LoadRegistration](load-registration.md),
the current Step Functions execution ID from `$$.Execution.Id`, and the Map
output as `validationResults`. Use the execution ID of the actual caller.
The stored `processingExecutionId` is the value against which it is checked.

This [T6b](test-scenarios.md) example shows results supplied out of order.

```json
{
  "registrationId": "REQ-T6b",
  "executionId": "exec-REQ-T6b",
  "studentId": "S16",
  "semester": "2026-FALL",
  "validationResults": [
    {
      "itemIndex": 1,
      "courseId": "CS201",
      "sectionId": "T6b",
      "valid": false,
      "rejectionReason": "PREREQUISITE_NOT_MET"
    },
    {
      "itemIndex": 0,
      "courseId": "ENG101",
      "sectionId": "T6b",
      "valid": true,
      "rejectionReason": null
    }
  ]
}
```

Pass exactly one result for every pending item. On a retry, results for
already decided items may be omitted or supplied again. An empty array is
valid when all items are decided. Every supplied index must identify a
stored item with matching course and section IDs. The handler checks the
whole input before writing. The Map output is trusted workflow data and
must come from ValidateCourse, never directly from the S3 submission.

## Output

The result contains all stored decisions, including previously decided items,
in ascending original `itemIndex` order. A business rejection affects only
its own item. The next pending item is still evaluated.

```json
{
  "registrationId": "REQ-T6b",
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

This is a mixed outcome. The request remains `PROCESSING`. A later step
determines the final request status. ProcessEnrollment does not send
notifications or change `processedAt`.

## Decision order

1. Preserve every stored `APPROVED` or `REJECTED` item. This includes
   `COURSE_ALREADY_SELECTED` decisions from LoadRegistration.
2. Read the student's semester version and registered credits **before**
   querying all enrollments for `studentId#semester`. Reads are strongly
   consistent and both item and enrollment queries follow all pages.
3. If the course is already enrolled under this registration and section,
   confirm the pending item as approved without incrementing any counter.
   An enrollment under a different registration yields `ALREADY_ENROLLED`.
4. Persist a negative validation result with its original reason. For
   positive results, recheck course and section existence. A missing record
   yields `COURSE_NOT_FOUND` or `SECTION_NOT_FOUND`.
5. Compare each requested meeting with every meeting of existing sections
   using same-day local times. Two meetings overlap when each starts before
   the other ends. Adjacent meetings are allowed. A conflict yields
   `TIMETABLE_CONFLICT`.
6. Reject with `CREDIT_LIMIT_EXCEEDED` if adding the course exceeds the
   student's own `maxCredits`. Equality is allowed. Reject with
   `SECTION_FULL` if `enrolledCount >= capacity`.
7. Attempt the approval transaction. Earlier approvals are visible to
   subsequent items in the same registration.

## Transactions and concurrency

Each approval uses one DynamoDB `TransactWriteItems` call. The four writes
and three condition checks succeed or fail together.

| Table | Operation and condition |
| --- | --- |
| RegistrationRequests | Check `PROCESSING`, execution ownership, student and semester. |
| Students | Check live `maxCredits` against the exact proposed total. |
| Courses | Check that the credit value used in the calculation still matches. |
| Enrollments | Insert the student-semester/course key only if absent. Store section, registration ID, credits and UTC enrollment time. |
| CourseSections | Increment occupancy by one only if a seat remains and the requested schedule still matches. |
| StudentSemesters | Increment registered credits and version together only if both the version and original balance still match the snapshot. |
| RegistrationItems | Require the matching course and section and a `PENDING` status. Set `APPROVED` and remove any rejection reason. |

Every enrollment writer must advance the student-semester version in the
same transaction as the enrollment change. This prevents two requests from
committing against the same timetable snapshot. The initialized semester
row must exist, and its balance and section counts must reflect existing
enrollments. Schedules of previously enrolled sections are assumed stable
during registration. Administrative schedule edits require separate coordination.

A rejection transaction checks ownership, pending item identity and the
semester version before saving `REJECTED` and its reason. Recovery of an
existing same-request enrollment checks its registration and section in
the transaction that approves the pending item. Neither path updates credits
or occupancy.

Conditional cancellations and transaction conflicts trigger a fresh read,
never an automatic business rejection. The handler makes up to four attempts
per item with randomized exponential backoff. It rechecks ownership and item
state, then recomputes the decision from fresh reads if still pending.
A lost write response can therefore be retried safely. Exhaustion raises
a technical exception. The caller may replay the original input or resume
with the remaining Map results.

Invalid input raises `ValueError`. A stale execution or wrong request state
raises `OwnershipError`. Missing required data, inconsistent records and AWS
errors propagate as technical failures. Earlier commits survive. No request
is finalized or marked failed by this handler.

## Controlled test failures

Fault injection is disabled by default. In an isolated test environment,
set `ENABLE_ENROLLMENT_TEST_FAULTS=true` and add a top-level `testFault`
to this handler's event. A disabled or unknown explicit fault raises
`ValueError` before database access. Registration IDs, section names and
S3 content alone never enable simulation. Neither control participates in
the request hash.

| testFault | Behavior |
| --- | --- |
| `T9` | After one approval, immediately before the next eligible enrollment write, conditionally set `transientFailureInjected` from false to true under ownership and pending-item guards. Raise `TemporaryEnrollmentFailure`. Retry with the same control. The durable marker prevents a second injection, including after an ownership change through failed-request resumption. |
| `T10` | With pending work, raise `PermanentEnrollmentFailure` before any write on every invocation carrying the control. The caller handles the terminal failure. |

## Local verification

Run `python -m pytest -q` from the repository root. The enrollment tests
use an in-memory mock that validates SDK request shapes, applies conditions
and stages writes atomically. It simulates competing commits and lost
responses without contacting AWS.
